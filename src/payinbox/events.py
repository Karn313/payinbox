"""The normalised event every provider's webhook is turned into."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from payinbox.errors import PayloadError


class EventKind(str, Enum):
    """What an event is about."""

    PAYMENT = "payment"
    REFUND = "refund"
    ORDER = "order"
    UNKNOWN = "unknown"


class PaymentStatus(str, Enum):
    """Provider-independent payment status."""

    PENDING = "pending"
    FAILED = "failed"
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    REFUNDED = "refunded"


class RefundStatus(str, Enum):
    """Provider-independent refund status."""

    PENDING = "pending"
    PROCESSED = "processed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """A verified webhook in one shape for all providers."""

    provider: str  # "razorpay" | "cashfree" | "phonepe"
    kind: EventKind
    event_type: str  # the provider's own name, e.g. "payment.captured"
    dedupe_key: str  # sha256 hex, built from signed fields only
    delivery_id: str | None = None  # unsigned header; informational
    payment_id: str | None = None  # tracker key
    order_id: str | None = None  # always the id reconcile accepts
    refund_id: str | None = None
    amount: int | None = None  # paise; the refund amount on REFUND events
    currency: str | None = None
    # What this event says about the payment.
    payment_status: PaymentStatus | None = None
    refund_status: RefundStatus | None = None
    occurred_at: datetime | None = None  # UTC
    error_code: str | None = None
    error_description: str | None = None
    body_authenticated: bool  # False for PhonePe, whose body is not signed
    raw: Mapping[str, Any]


def rupees_to_paise(value: Decimal | int | str) -> int:
    """Convert a rupee amount to integer paise without ever rounding.

    Raises TypeError for anything but a Decimal, int or str, and PayloadError
    for a value that is not a whole number of paise.
    """
    # A float has already lost precision, and a bool is an int in name only
    # (True would be one rupee), so there is nothing exact to convert. Other
    # JSON types (list, dict) are refused here too, before Decimal sees them.
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise TypeError(
            f"{type(value).__name__} is not an exact amount; pass Decimal, int or str"
        )
    try:
        paise = Decimal(value) * 100
    # ArithmeticError: InvalidOperation (not a number) or Overflow (too large).
    except ArithmeticError:
        raise PayloadError(f"not a rupee amount: {value!r}") from None
    if not paise.is_finite() or paise != paise.to_integral_value():
        raise PayloadError(f"not a whole number of paise: {value!r}")
    return int(paise)


def rupees_to_paise_or_none(value: Decimal | int | str | None) -> int | None:
    """`rupees_to_paise` for a field that may be absent: `None` stays `None`."""
    return None if value is None else rupees_to_paise(value)
