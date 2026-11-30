"""Razorpay webhooks: hex HMAC-SHA256 of the raw body, keyed by the webhook secret."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping, Sequence
from typing import Any

from payinbox.errors import InvalidSignatureError, MissingSignatureError
from payinbox.events import Event, EventKind, PaymentStatus, RefundStatus
from payinbox.providers.base import (
    Provider,
    event_name,
    from_epoch,
    integer_paise,
    load_json,
    required_id,
    secret_list,
)

SIGNATURE_HEADER = "x-razorpay-signature"
EVENT_ID_HEADER = "x-razorpay-event-id"

PAYMENT_STATUS: Mapping[str, PaymentStatus] = {
    "created": PaymentStatus.PENDING,
    "failed": PaymentStatus.FAILED,
    "authorized": PaymentStatus.AUTHORIZED,
    "captured": PaymentStatus.CAPTURED,
    "refunded": PaymentStatus.REFUNDED,
}

_PAYMENT_EVENTS = {"payment.authorized", "payment.captured", "payment.failed"}
_REFUND_STATUS = {
    "refund.created": RefundStatus.PENDING,
    "refund.processed": RefundStatus.PROCESSED,
    "refund.failed": RefundStatus.FAILED,
}


def _signature(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def sign_headers(body: bytes, secret: str) -> dict[str, str]:
    """Return the headers Razorpay would send for `body` (for tests and the CLI)."""
    return {SIGNATURE_HEADER: _signature(secret, body)}


class Razorpay(Provider):
    """Razorpay webhook verifier and parser.

    Pass every secret that may still be in use: after a rotation Razorpay
    retries old events signed with the old secret.
    """

    name = "razorpay"

    def __init__(self, secrets: str | Sequence[str]) -> None:
        self._secrets = secret_list(secrets)

    def _verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        given = headers.get(SIGNATURE_HEADER)
        if given is None:
            raise MissingSignatureError(f"missing {SIGNATURE_HEADER} header")
        # Compared as bytes: compare_digest raises TypeError on non-ASCII str.
        # surrogateescape: a lone surrogate must not match, but must not crash.
        given_bytes = given.encode("utf-8", "surrogateescape")
        if not any(
            hmac.compare_digest(_signature(secret, body).encode(), given_bytes)
            for secret in self._secrets
        ):
            raise InvalidSignatureError("signature does not match any secret")

    def _parse(self, body: bytes, headers: Mapping[str, str]) -> Event:
        data = load_json(body)
        event_type = event_name(data, "event")
        # The event id header is outside the signature, so it is reported but
        # never used for de-duplication.
        delivery_id = headers.get(EVENT_ID_HEADER)

        if event_type in _PAYMENT_EVENTS:
            kind = EventKind.PAYMENT
            payment = _entity(data, "payment")
            primary_id = required_id(payment, "id")
            fields = {
                "payment_id": primary_id,
                "order_id": payment.get("order_id"),
                "amount": integer_paise(payment.get("amount")),
                "currency": payment.get("currency"),
                "error_code": payment.get("error_code"),
                "error_description": payment.get("error_description"),
            }
        elif event_type == "order.paid":
            kind = EventKind.ORDER
            order = _entity(data, "order")
            payment = _entity(data, "payment")
            primary_id = required_id(order, "id")
            fields = {
                "payment_id": payment.get("id"),
                "order_id": primary_id,
                "amount": integer_paise(order.get("amount_paid")),
                "currency": order.get("currency"),
            }
        elif event_type in _REFUND_STATUS:
            kind = EventKind.REFUND
            refund = _entity(data, "refund")
            payment = _entity(data, "payment")
            primary_id = required_id(refund, "id")
            fields = {
                "payment_id": refund.get("payment_id"),
                "order_id": payment.get("order_id"),
                "refund_id": primary_id,
                "amount": integer_paise(refund.get("amount")),
                "currency": refund.get("currency"),
                "refund_status": _REFUND_STATUS[event_type],
            }
        else:
            return self._unknown_event(event_type, data, body, delivery_id=delivery_id)

        created_at = data["created_at"]
        return self._event(
            kind,
            event_type,
            data,
            (event_type, primary_id, created_at),
            delivery_id=delivery_id,
            payment_status=PAYMENT_STATUS.get(payment.get("status")),
            occurred_at=from_epoch(created_at),
            **fields,
        )


def _entity(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return `payload.<name>.entity`, or an empty mapping if it is absent."""
    return data["payload"].get(name, {}).get("entity", {})
