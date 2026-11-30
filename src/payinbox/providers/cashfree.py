"""Cashfree webhooks: base64 HMAC-SHA256 of timestamp + raw body, no separator."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from payinbox.errors import (
    InvalidSignatureError,
    MissingSignatureError,
    TimestampError,
)
from payinbox.events import (
    Event,
    EventKind,
    PaymentStatus,
    RefundStatus,
    rupees_to_paise_or_none,
)
from payinbox.providers.base import (
    Provider,
    event_name,
    load_json,
    required_id,
    secret_list,
)

SIGNATURE_HEADER = "x-webhook-signature"
TIMESTAMP_HEADER = "x-webhook-timestamp"

PAYMENT_STATUS: Mapping[str, PaymentStatus] = {
    "PENDING": PaymentStatus.PENDING,
    "NOT_ATTEMPTED": PaymentStatus.PENDING,
    "FAILED": PaymentStatus.FAILED,
    "USER_DROPPED": PaymentStatus.FAILED,
    "CANCELLED": PaymentStatus.FAILED,
    "VOID": PaymentStatus.FAILED,
    "SUCCESS": PaymentStatus.CAPTURED,
}

_PAYMENT_EVENTS = {
    "PAYMENT_SUCCESS_WEBHOOK",
    "PAYMENT_FAILED_WEBHOOK",
    "PAYMENT_USER_DROPPED_WEBHOOK",
}
_REFUND_STATUS = {
    "SUCCESS": RefundStatus.PROCESSED,
    "PENDING": RefundStatus.PENDING,
    "CANCELLED": RefundStatus.FAILED,
}


def _signature(secret: str, timestamp: str, body: bytes) -> str:
    # surrogateescape: the timestamp is a header value, and one holding a lone
    # surrogate must fail the comparison, not crash.
    signed = timestamp.encode("utf-8", "surrogateescape") + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256)
    return base64.b64encode(digest.digest()).decode()


def sign_headers(
    body: bytes, secret: str, *, timestamp: str | None = None
) -> dict[str, str]:
    """Return the headers Cashfree would send for `body` (for tests and the CLI).

    `timestamp` defaults to the current time in milliseconds.
    """
    if timestamp is None:
        timestamp = str(int(time.time() * 1000))
    return {
        SIGNATURE_HEADER: _signature(secret, timestamp, body),
        TIMESTAMP_HEADER: timestamp,
    }


class Cashfree(Provider):
    """Cashfree Payments webhook verifier and parser.

    `tolerance_seconds` rejects requests whose signed timestamp is too far
    from `clock()`. It is off by default because Cashfree retries for up to
    30 minutes and it is not documented whether a retry gets a new timestamp.
    """

    name = "cashfree"

    def __init__(
        self,
        secrets: str | Sequence[str],
        *,
        tolerance_seconds: float | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._secrets = secret_list(secrets)
        self._tolerance_seconds = tolerance_seconds
        self._clock = clock

    def _verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        given = headers.get(SIGNATURE_HEADER)
        timestamp = headers.get(TIMESTAMP_HEADER)
        if given is None or timestamp is None:
            raise MissingSignatureError(
                f"missing {SIGNATURE_HEADER} or {TIMESTAMP_HEADER} header"
            )
        # Compared as bytes: compare_digest raises TypeError on non-ASCII str.
        given_bytes = given.encode("utf-8", "surrogateescape")
        if not any(
            hmac.compare_digest(
                _signature(secret, timestamp, body).encode(), given_bytes
            )
            for secret in self._secrets
        ):
            raise InvalidSignatureError("signature does not match any secret")
        # Checked after the signature, which covers the timestamp: only a
        # timestamp Cashfree really sent is worth judging.
        if self._tolerance_seconds is not None:
            self._check_timestamp(timestamp, self._tolerance_seconds)

    def _check_timestamp(self, timestamp: str, tolerance_seconds: float) -> None:
        try:
            sent_at = float(int(timestamp))
        # OverflowError: an integer with too many digits for a float.
        except (ValueError, OverflowError):
            raise TimestampError(f"timestamp is not a number: {timestamp!r}") from None
        # The unit is undocumented; 13 or more digits can only be milliseconds.
        if sent_at >= 10**12:
            sent_at /= 1000
        if abs(self._clock() - sent_at) > tolerance_seconds:
            raise TimestampError("timestamp is outside the allowed tolerance")

    def _parse(self, body: bytes, headers: Mapping[str, str]) -> Event:
        data = load_json(body)
        event_type = event_name(data, "type")
        # Neither idempotency header is signed, so they are reported but never
        # used for de-duplication. The docs use both names.
        delivery_id = headers.get("x-idempotency-key") or headers.get(
            "x-idempotency-header"
        )

        if event_type in _PAYMENT_EVENTS:
            kind = EventKind.PAYMENT
            payment = data["data"]["payment"]
            error = data["data"].get("error_details") or {}
            primary_id = str(required_id(payment, "cf_payment_id"))
            key_parts = [event_type, primary_id]
            fields = {
                "payment_id": primary_id,
                "order_id": data["data"].get("order", {}).get("order_id"),
                "amount": rupees_to_paise_or_none(payment.get("payment_amount")),
                "currency": payment.get("payment_currency"),
                "payment_status": PAYMENT_STATUS.get(payment.get("payment_status")),
                "error_code": error.get("error_code"),
                "error_description": error.get("error_description"),
            }
        elif event_type == "REFUND_STATUS_WEBHOOK":
            kind = EventKind.REFUND
            refund = data["data"]["refund"]
            primary_id = str(required_id(refund, "cf_refund_id"))
            # One refund reports several statuses, and two of them can carry
            # the same event_time, so the status is part of the key.
            key_parts = [event_type, primary_id, refund.get("refund_status")]
            fields = {
                "payment_id": _text(refund.get("cf_payment_id")),
                "order_id": refund.get("order_id"),
                "refund_id": primary_id,
                "amount": rupees_to_paise_or_none(refund.get("refund_amount")),
                "currency": refund.get("refund_currency"),
                "refund_status": _REFUND_STATUS.get(refund.get("refund_status")),
            }
        else:
            return self._unknown_event(event_type, data, body, delivery_id=delivery_id)

        event_time = data["event_time"]
        return self._event(
            kind,
            event_type,
            data,
            (*key_parts, event_time),
            delivery_id=delivery_id,
            occurred_at=_parse_time(event_time),
            **fields,
        )


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _parse_time(value: Any) -> datetime | None:
    """Parse an ISO 8601 time with an offset to UTC; `None` if it is not one."""
    try:
        # Python 3.10's fromisoformat does not accept a trailing "Z".
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)
