"""PhonePe webhooks (Standard Checkout v2, "SHA" mode).

The `Authorization` header is `sha256("username:password")` and is the same
on every request. The body is not signed, so anyone who has seen the header can
forge a body: confirm a payment through the order-status API before treating
it as paid.

The dedupe key (`event|orderId|state`) is built from that unsigned body too. A
handler must therefore raise when the status API does not confirm what the
webhook claims. Raising releases the claim, so the response is 500 and PhonePe
retries. A handler that returns normally commits the key, and the real event
is then answered as a duplicate for the whole retention period.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping, Sequence

from payinbox.errors import InvalidSignatureError, MissingSignatureError
from payinbox.events import Event, EventKind, PaymentStatus, RefundStatus
from payinbox.providers.base import (
    Provider,
    event_name,
    from_epoch,
    integer_paise,
    load_json,
    required_id,
)

AUTH_HEADER = "authorization"

PAYMENT_STATUS: Mapping[str, PaymentStatus] = {
    "PENDING": PaymentStatus.PENDING,
    "FAILED": PaymentStatus.FAILED,
    "COMPLETED": PaymentStatus.CAPTURED,
}

_ORDER_EVENTS = {"checkout.order.completed", "checkout.order.failed"}
_REFUND_EVENTS = {"pg.refund.completed", "pg.refund.failed"}
_REFUND_STATUS = {
    "COMPLETED": RefundStatus.PROCESSED,
    "FAILED": RefundStatus.FAILED,
    "PENDING": RefundStatus.PENDING,
}


def _signature(username: str, password: str) -> str:
    return hashlib.sha256(f"{username}:{password}".encode()).hexdigest()


def auth_headers(username: str, password: str) -> dict[str, str]:
    """Return the header PhonePe would send (for tests and the CLI)."""
    return {AUTH_HEADER: _signature(username, password)}


class PhonePe(Provider):
    """PhonePe webhook verifier and parser.

    `credentials` is a list of the (username, password) pairs configured for
    the webhook. Events carry `body_authenticated=False`.
    """

    name = "phonepe"
    body_authenticated = False

    def __init__(self, credentials: Sequence[tuple[str, str]]) -> None:
        self._expected = []
        for pair in credentials:
            # A bare ("user", "pass") would otherwise be read as two pairs.
            if not (
                isinstance(pair, (tuple, list))
                and len(pair) == 2
                and all(isinstance(part, str) and part for part in pair)
            ):
                raise ValueError(
                    "credentials must be a list of (username, password) pairs "
                    "of non-empty strings"
                )
            self._expected.append(_signature(*pair))
        if not self._expected:
            raise ValueError("at least one (username, password) pair is required")

    def _verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        # Letter case and any scheme prefix are undocumented, so compare the
        # last token case-insensitively.
        tokens = headers.get(AUTH_HEADER, "").split()
        if not tokens:
            raise MissingSignatureError(f"missing {AUTH_HEADER} header")
        # Compared as bytes: compare_digest raises TypeError on non-ASCII str.
        # surrogateescape: a lone surrogate must not match, but must not crash.
        given = tokens[-1].lower().encode("utf-8", "surrogateescape")
        if not any(
            hmac.compare_digest(expected.encode(), given) for expected in self._expected
        ):
            raise InvalidSignatureError("authorization does not match any credentials")

    def _parse(self, body: bytes, headers: Mapping[str, str]) -> Event:
        data = load_json(body)
        event_type = event_name(data, "event")

        if event_type in _ORDER_EVENTS:
            payload = data["payload"]
            state = payload["state"]
            order_id = required_id(payload, "orderId")
            last_attempt = (payload.get("paymentDetails") or [{}])[-1]
            return self._event(
                EventKind.PAYMENT,
                event_type,
                data,
                (event_type, order_id, state),
                payment_id=order_id,
                order_id=payload.get("merchantOrderId"),
                amount=integer_paise(payload.get("amount")),
                payment_status=PAYMENT_STATUS.get(state),
                occurred_at=from_epoch(
                    last_attempt.get("timestamp"), milliseconds=True
                ),
                error_code=last_attempt.get("errorCode"),
            )
        if event_type in _REFUND_EVENTS:
            payload = data["payload"]
            state = payload["state"]
            refund_id = required_id(payload, "refundId")
            return self._event(
                EventKind.REFUND,
                event_type,
                data,
                (event_type, refund_id, state),
                refund_id=refund_id,
                amount=integer_paise(payload.get("amount")),
                refund_status=_REFUND_STATUS.get(state),
                occurred_at=from_epoch(payload.get("timestamp"), milliseconds=True),
            )
        return self._unknown_event(event_type, data, body)
