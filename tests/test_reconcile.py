"""Reconcile: the request each fetcher sends and the snapshots it returns."""

import base64
import dataclasses
import json

import httpx
import pytest

from payinbox import PayloadError, PaymentStatus
from payinbox.providers import cashfree, phonepe, razorpay
from payinbox.reconcile import (
    PaymentSnapshot,
    cashfree_payments,
    phonepe_payments,
    razorpay_payments,
)

RAZORPAY_KEYS = {"key_id": "rzp_test_key", "key_secret": "rzp_test_secret"}
CASHFREE_KEYS = {"client_id": "cf_client", "client_secret": "cf_secret"}
PHONEPE_KEYS = {"access_token": "phonepe_token"}
# Needs quoting: a raw "/" would add a path segment and a raw "?" a query.
ODD_ID = "order/1 a?b"
ODD_ID_QUOTED = "order%2F1%20a%3Fb"


async def fetch(fetcher, order_id, *, status_code=200, content=b"", **kwargs):
    """Run a fetcher against a canned response; return its result and request."""
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status_code, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await fetcher(client, order_id, **kwargs)
    (request,) = requests
    return result, request


def body(payload):
    return json.dumps(payload).encode()


def test_snapshot_is_frozen():
    snapshot = PaymentSnapshot(
        "razorpay", "order_1", "pay_1", PaymentStatus.CAPTURED, 100, "INR", {}
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.status = PaymentStatus.FAILED


# --- razorpay --------------------------------------------------------------


def razorpay_body(*items):
    return body({"entity": "collection", "count": len(items), "items": list(items)})


async def test_razorpay_request_and_snapshots():
    captured = {
        "id": "pay_2",
        "order_id": "order_1",
        "amount": 17050,
        "currency": "INR",
        "status": "captured",
    }
    failed = {**captured, "id": "pay_1", "status": "failed"}
    snapshots, request = await fetch(
        razorpay_payments,
        "order_1",
        content=razorpay_body(failed, captured),
        **RAZORPAY_KEYS,
    )
    assert request.method == "GET"
    assert str(request.url) == "https://api.razorpay.com/v1/orders/order_1/payments"
    basic = base64.b64encode(b"rzp_test_key:rzp_test_secret").decode()
    assert request.headers["authorization"] == f"Basic {basic}"
    assert snapshots == [
        PaymentSnapshot(
            "razorpay", "order_1", "pay_1", PaymentStatus.FAILED, 17050, "INR", failed
        ),
        PaymentSnapshot(
            "razorpay",
            "order_1",
            "pay_2",
            PaymentStatus.CAPTURED,
            17050,
            "INR",
            captured,
        ),
    ]


@pytest.mark.parametrize(("status", "expected"), razorpay.PAYMENT_STATUS.items())
async def test_razorpay_status_map(status, expected):
    content = razorpay_body({"id": "pay_1", "status": status})
    snapshots, _ = await fetch(
        razorpay_payments, "order_1", content=content, **RAZORPAY_KEYS
    )
    assert snapshots[0].status is expected


async def test_razorpay_order_id_is_quoted():
    _, request = await fetch(
        razorpay_payments, ODD_ID, content=razorpay_body(), **RAZORPAY_KEYS
    )
    assert request.url.raw_path == f"/v1/orders/{ODD_ID_QUOTED}/payments".encode()


async def test_razorpay_order_without_payments():
    snapshots, _ = await fetch(
        razorpay_payments, "order_1", content=razorpay_body(), **RAZORPAY_KEYS
    )
    assert snapshots == []


# --- cashfree --------------------------------------------------------------

# Literal bytes, not json.dumps: the amount must reach the parser as "170.50".
CASHFREE_BODY = (
    b'[{"cf_payment_id":9001,"order_id":"order_1","payment_status":"SUCCESS",'
    b'"payment_amount":170.50,"payment_currency":"INR"}]'
)


@pytest.mark.parametrize(
    ("sandbox", "host"),
    [(False, "api.cashfree.com"), (True, "sandbox.cashfree.com")],
)
async def test_cashfree_request(sandbox, host):
    _, request = await fetch(
        cashfree_payments,
        "order_1",
        content=CASHFREE_BODY,
        sandbox=sandbox,
        **CASHFREE_KEYS,
    )
    assert request.method == "GET"
    assert str(request.url) == f"https://{host}/pg/orders/order_1/payments"
    assert request.headers["x-client-id"] == "cf_client"
    assert request.headers["x-client-secret"] == "cf_secret"
    assert request.headers["x-api-version"] == "2025-01-01"


async def test_cashfree_api_version_can_be_set():
    _, request = await fetch(
        cashfree_payments,
        "order_1",
        content=b"[]",
        api_version="2023-08-01",
        **CASHFREE_KEYS,
    )
    assert request.headers["x-api-version"] == "2023-08-01"


async def test_cashfree_rupees_become_paise_without_floats():
    snapshots, _ = await fetch(
        cashfree_payments, "order_1", content=CASHFREE_BODY, **CASHFREE_KEYS
    )
    (snapshot,) = snapshots
    assert snapshot.provider == "cashfree"
    assert snapshot.order_id == "order_1"
    assert snapshot.payment_id == "9001"
    assert snapshot.status is PaymentStatus.CAPTURED
    assert snapshot.amount == 17050
    assert type(snapshot.amount) is int
    assert snapshot.currency == "INR"
    assert not any(isinstance(value, float) for value in snapshot.raw.values())


async def test_cashfree_amount_that_is_not_whole_paise_is_a_payload_error():
    content = CASHFREE_BODY.replace(b"170.50", b"170.505")
    with pytest.raises(PayloadError):
        await fetch(cashfree_payments, "order_1", content=content, **CASHFREE_KEYS)


@pytest.mark.parametrize(("status", "expected"), cashfree.PAYMENT_STATUS.items())
async def test_cashfree_status_map(status, expected):
    content = body([{"cf_payment_id": 1, "payment_status": status}])
    snapshots, _ = await fetch(
        cashfree_payments, "order_1", content=content, **CASHFREE_KEYS
    )
    assert snapshots[0].status is expected
    assert snapshots[0].amount is None


async def test_cashfree_order_id_is_quoted():
    _, request = await fetch(cashfree_payments, ODD_ID, content=b"[]", **CASHFREE_KEYS)
    assert request.url.raw_path == f"/pg/orders/{ODD_ID_QUOTED}/payments".encode()


async def test_cashfree_order_without_payments():
    snapshots, _ = await fetch(
        cashfree_payments, "order_1", content=b"[]", **CASHFREE_KEYS
    )
    assert snapshots == []


# --- phonepe ---------------------------------------------------------------

PHONEPE_ORDER = {
    "orderId": "OMO123",
    "state": "COMPLETED",
    "amount": 17050,
    "paymentDetails": [{"transactionId": "T1", "state": "COMPLETED"}],
}


@pytest.mark.parametrize(
    ("sandbox", "base"),
    [
        (False, "https://api.phonepe.com/apis/pg"),
        (True, "https://api-preprod.phonepe.com/apis/pg-sandbox"),
    ],
)
async def test_phonepe_request(sandbox, base):
    _, request = await fetch(
        phonepe_payments,
        "order_1",
        content=body(PHONEPE_ORDER),
        sandbox=sandbox,
        **PHONEPE_KEYS,
    )
    assert request.method == "GET"
    assert str(request.url) == f"{base}/checkout/v2/order/order_1/status?details=true"
    assert request.headers["authorization"] == "O-Bearer phonepe_token"


async def test_phonepe_returns_one_order_level_snapshot():
    snapshots, _ = await fetch(
        phonepe_payments, "order_1", content=body(PHONEPE_ORDER), **PHONEPE_KEYS
    )
    assert snapshots == [
        PaymentSnapshot(
            "phonepe",
            "order_1",
            "OMO123",
            PaymentStatus.CAPTURED,
            17050,
            None,
            PHONEPE_ORDER,
        )
    ]


async def test_phonepe_payment_id_falls_back_to_the_merchant_order_id():
    # No payment was attempted, so there is no orderId and no amount.
    snapshots, _ = await fetch(
        phonepe_payments, "order_1", content=body({"state": "PENDING"}), **PHONEPE_KEYS
    )
    (snapshot,) = snapshots
    assert snapshot.payment_id == "order_1"
    assert snapshot.status is PaymentStatus.PENDING
    assert snapshot.amount is None


@pytest.mark.parametrize(("state", "expected"), phonepe.PAYMENT_STATUS.items())
async def test_phonepe_status_map(state, expected):
    snapshots, _ = await fetch(
        phonepe_payments, "order_1", content=body({"state": state}), **PHONEPE_KEYS
    )
    assert snapshots[0].status is expected


async def test_phonepe_order_id_is_quoted():
    _, request = await fetch(
        phonepe_payments, ODD_ID, content=body(PHONEPE_ORDER), **PHONEPE_KEYS
    )
    assert request.url.raw_path == (
        f"/apis/pg/checkout/v2/order/{ODD_ID_QUOTED}/status?details=true".encode()
    )


# --- all providers ---------------------------------------------------------

UNKNOWN_STATUS = [
    (razorpay_payments, RAZORPAY_KEYS, {"items": [{"id": "pay_1", "status": "new"}]}),
    (cashfree_payments, CASHFREE_KEYS, [{"cf_payment_id": 1, "payment_status": "NEW"}]),
    (phonepe_payments, PHONEPE_KEYS, {"orderId": "OMO123", "state": "NEW"}),
    # A missing status is as unusable as an unrecognised one.
    (phonepe_payments, PHONEPE_KEYS, {"orderId": "OMO123"}),
]


@pytest.mark.parametrize(("fetcher", "keys", "payload"), UNKNOWN_STATUS)
async def test_unrecognised_status_is_a_payload_error(fetcher, keys, payload):
    with pytest.raises(PayloadError, match="unrecognised payment status"):
        await fetch(fetcher, "order_1", content=body(payload), **keys)


MALFORMED = [
    (razorpay_payments, RAZORPAY_KEYS, {}),
    (razorpay_payments, RAZORPAY_KEYS, []),
    (razorpay_payments, RAZORPAY_KEYS, {"items": None}),
    (razorpay_payments, RAZORPAY_KEYS, {"items": [{"status": "captured"}]}),
    (razorpay_payments, RAZORPAY_KEYS, {"items": ["pay_1"]}),
    (
        razorpay_payments,
        RAZORPAY_KEYS,
        {"items": [{"id": None, "status": "captured"}]},
    ),
    (
        razorpay_payments,
        RAZORPAY_KEYS,
        {"items": [{"id": "pay_1", "status": "captured", "amount": "x"}]},
    ),
    (cashfree_payments, CASHFREE_KEYS, None),
    (cashfree_payments, CASHFREE_KEYS, {"message": "ok"}),
    (cashfree_payments, CASHFREE_KEYS, [{"payment_status": "SUCCESS"}]),
    (cashfree_payments, CASHFREE_KEYS, [7]),
    (
        cashfree_payments,
        CASHFREE_KEYS,
        [{"cf_payment_id": 1, "payment_status": "SUCCESS", "payment_amount": True}],
    ),
    (phonepe_payments, PHONEPE_KEYS, []),
    (phonepe_payments, PHONEPE_KEYS, "text"),
    (phonepe_payments, PHONEPE_KEYS, {"state": "COMPLETED", "amount": "1"}),
]


@pytest.mark.parametrize(("fetcher", "keys", "payload"), MALFORMED)
async def test_unexpected_200_body_is_a_payload_error(fetcher, keys, payload):
    with pytest.raises(PayloadError):
        await fetch(fetcher, "order_1", content=body(payload), **keys)


@pytest.mark.parametrize(
    ("fetcher", "keys"),
    [
        (razorpay_payments, RAZORPAY_KEYS),
        (cashfree_payments, CASHFREE_KEYS),
        (phonepe_payments, PHONEPE_KEYS),
    ],
)
@pytest.mark.parametrize("order_id", ["", ".", ".."])
async def test_order_id_that_would_change_the_path_sends_nothing(
    fetcher, keys, order_id
):
    # httpx normalises "." and ".." segments, so ".." would reach the endpoint
    # one level up (for Razorpay, the list of all the account's payments).
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=b"{}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="not an order id"):
            await fetcher(client, order_id, **keys)
    assert requests == []


@pytest.mark.parametrize(
    ("fetcher", "keys"),
    [
        (razorpay_payments, RAZORPAY_KEYS),
        (cashfree_payments, CASHFREE_KEYS),
        (phonepe_payments, PHONEPE_KEYS),
    ],
)
async def test_404_raises_http_status_error_without_secrets(fetcher, keys):
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await fetch(
            fetcher, "order_1", status_code=404, content=b'{"error":"x"}', **keys
        )
    assert raised.value.response.status_code == 404
    assert not any(secret in str(raised.value) for secret in keys.values())
