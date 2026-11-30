"""Ask a provider's API what really happened to an order's payments.

Webhooks can be late, lost or (for PhonePe) forged, so these helpers fetch the
current state. The caller owns the `httpx.AsyncClient`; HTTP errors are
raised by `raise_for_status()` and are not retried or wrapped.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from payinbox.errors import PayloadError
from payinbox.events import PaymentStatus, rupees_to_paise_or_none
from payinbox.providers import cashfree, phonepe, razorpay
from payinbox.providers.base import integer_paise, required_id


@dataclass(frozen=True, slots=True)
class PaymentSnapshot:
    """The state of one payment as the provider's API reports it now."""

    provider: str  # "razorpay" | "cashfree" | "phonepe"
    order_id: str  # the id the fetcher was called with
    payment_id: str
    status: PaymentStatus
    amount: int | None  # paise
    currency: str | None
    raw: Mapping[str, Any]


async def razorpay_payments(
    client: httpx.AsyncClient, order_id: str, *, key_id: str, key_secret: str
) -> list[PaymentSnapshot]:
    """Return every payment attempted on a Razorpay order."""
    url = f"https://api.razorpay.com/v1/orders/{_quote(order_id)}/payments"
    data = await _get_json(client, url, auth=(key_id, key_secret))
    with _malformed_as_payload_error("razorpay"):
        return [
            PaymentSnapshot(
                provider="razorpay",
                order_id=order_id,
                payment_id=required_id(item, "id"),
                status=_status("razorpay", razorpay.PAYMENT_STATUS, item.get("status")),
                amount=integer_paise(item.get("amount")),
                currency=item.get("currency"),
                raw=item,
            )
            for item in data["items"]
        ]


async def cashfree_payments(
    client: httpx.AsyncClient,
    order_id: str,
    *,
    client_id: str,
    client_secret: str,
    api_version: str = "2025-01-01",
    sandbox: bool = False,
) -> list[PaymentSnapshot]:
    """Return every payment attempted on a Cashfree order."""
    host = "sandbox.cashfree.com" if sandbox else "api.cashfree.com"
    url = f"https://{host}/pg/orders/{_quote(order_id)}/payments"
    headers = {
        "x-api-version": api_version,
        "x-client-id": client_id,
        "x-client-secret": client_secret,
    }
    items = await _get_json(client, url, headers=headers)
    with _malformed_as_payload_error("cashfree"):
        return [
            PaymentSnapshot(
                provider="cashfree",
                order_id=order_id,
                payment_id=str(item["cf_payment_id"]),
                status=_status(
                    "cashfree", cashfree.PAYMENT_STATUS, item.get("payment_status")
                ),
                amount=rupees_to_paise_or_none(item.get("payment_amount")),
                currency=item.get("payment_currency"),
                raw=item,
            )
            for item in items
        ]


async def phonepe_payments(
    client: httpx.AsyncClient,
    merchant_order_id: str,
    *,
    access_token: str,
    sandbox: bool = False,
) -> list[PaymentSnapshot]:
    """Return a PhonePe order's state as a list of one order-level snapshot.

    PhonePe reports one state for the whole order; the individual attempts
    are in `raw["paymentDetails"]`.
    """
    base = (
        "https://api-preprod.phonepe.com/apis/pg-sandbox"
        if sandbox
        else "https://api.phonepe.com/apis/pg"
    )
    url = f"{base}/checkout/v2/order/{_quote(merchant_order_id)}/status"
    data = await _get_json(
        client,
        url,
        params={"details": "true"},
        headers={"Authorization": f"O-Bearer {access_token}"},
    )
    with _malformed_as_payload_error("phonepe"):
        return [
            PaymentSnapshot(
                provider="phonepe",
                order_id=merchant_order_id,
                payment_id=data.get("orderId") or merchant_order_id,
                status=_status("phonepe", phonepe.PAYMENT_STATUS, data.get("state")),
                amount=integer_paise(data.get("amount")),
                currency=None,
                raw=data,
            )
        ]


async def _get_json(client: httpx.AsyncClient, url: str, **kwargs: Any) -> Any:
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    # Not response.json(): that reads Cashfree's rupee amounts as floats.
    return json.loads(response.content, parse_float=Decimal)


@contextmanager
def _malformed_as_payload_error(provider: str) -> Iterator[None]:
    """Turn a 200 body of the wrong shape into `PayloadError`, as providers do."""
    try:
        yield
    except (KeyError, TypeError, AttributeError) as exc:
        raise PayloadError(f"{provider}: malformed response: {exc!r}") from exc


def _quote(order_id: str) -> str:
    """Percent-quote an id so it stays one path segment.

    Quoting leaves "." and ".." as they are, and an HTTP client resolves those
    (and drops an empty segment), which would request a different endpoint.
    They are not order ids, so they raise ValueError.
    """
    if order_id in ("", ".", ".."):
        raise ValueError(f"not an order id: {order_id!r}")
    return quote(order_id, safe="")


def _status(
    provider: str, statuses: Mapping[str, PaymentStatus], value: Any
) -> PaymentStatus:
    # Guessing a status for a payment would be worse than failing loudly.
    if value not in statuses:
        raise PayloadError(f"{provider}: unrecognised payment status: {value!r}")
    return statuses[value]
