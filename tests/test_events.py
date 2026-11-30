"""Errors, enums, the Event dataclass and rupees_to_paise."""

import dataclasses
from decimal import Decimal

import pytest

import payinbox
from payinbox.events import (
    Event,
    EventKind,
    PaymentStatus,
    RefundStatus,
    rupees_to_paise,
    rupees_to_paise_or_none,
)


@pytest.mark.parametrize(
    ("value", "paise"),
    [
        ("170.00", 17000),
        (Decimal("170.00"), 17000),
        (Decimal("0.1"), 10),
        ("0.01", 1),
        (170, 17000),
        ("1.000", 100),
    ],
)
def test_rupees_to_paise(value, paise):
    result = rupees_to_paise(value)
    assert result == paise
    assert type(result) is int


def test_rupees_to_paise_rejects_float():
    with pytest.raises(TypeError):
        rupees_to_paise(170.0)


def test_rupees_to_paise_rejects_bool():
    # bool is an int subclass: True would otherwise be one rupee.
    with pytest.raises(TypeError):
        rupees_to_paise(True)


@pytest.mark.parametrize("value", [[], {}, None])
def test_rupees_to_paise_rejects_other_json_types(value):
    # Decimal([]) would raise a bare ValueError, which is not a 400.
    with pytest.raises(TypeError):
        rupees_to_paise(value)


def test_rupees_to_paise_or_none():
    assert rupees_to_paise_or_none(None) is None
    assert rupees_to_paise_or_none("1.50") == 150


@pytest.mark.parametrize(
    "value",
    [
        "1.005",
        Decimal("0.001"),
        "abc",
        "",
        "NaN",
        "Infinity",
        # Too large to multiply: decimal.Overflow, not InvalidOperation.
        "1e9999999999",
        Decimal("1e9999999999"),
    ],
)
def test_rupees_to_paise_rejects_what_it_cannot_convert_exactly(value):
    with pytest.raises(payinbox.PayloadError):
        rupees_to_paise(value)


@pytest.mark.parametrize("enum", [EventKind, PaymentStatus, RefundStatus])
def test_enum_values_are_lowercase_member_names(enum):
    assert all(member.value == member.name.lower() for member in enum)


def test_enum_members():
    assert [m.name for m in EventKind] == ["PAYMENT", "REFUND", "ORDER", "UNKNOWN"]
    assert [m.name for m in PaymentStatus] == [
        "PENDING",
        "FAILED",
        "AUTHORIZED",
        "CAPTURED",
        "REFUNDED",
    ]
    assert [m.name for m in RefundStatus] == ["PENDING", "PROCESSED", "FAILED"]


def test_event_is_frozen():
    event = Event(
        provider="razorpay",
        kind=EventKind.PAYMENT,
        event_type="payment.captured",
        dedupe_key="0" * 64,
        delivery_id=None,
        payment_id="pay_1",
        order_id="order_1",
        refund_id=None,
        amount=17000,
        currency="INR",
        payment_status=PaymentStatus.CAPTURED,
        refund_status=None,
        occurred_at=None,
        error_code=None,
        error_description=None,
        body_authenticated=True,
        raw={},
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.amount = 1


def test_event_optional_fields_default_to_none():
    event = Event(
        provider="razorpay",
        kind=EventKind.UNKNOWN,
        event_type="invoice.paid",
        dedupe_key="0" * 64,
        body_authenticated=True,
        raw={},
    )
    optional = {
        field.name
        for field in dataclasses.fields(Event)
        if field.default is not dataclasses.MISSING
    }
    assert len(optional) == 11
    assert all(getattr(event, name) is None for name in optional)


def test_event_fields_are_keyword_only():
    # One positional value per field: accepted before the fields were kw_only.
    values = ["razorpay", EventKind.UNKNOWN, "invoice.paid", "0" * 64]
    values += [None] * 11 + [True, {}]
    assert len(values) == len(dataclasses.fields(Event))
    with pytest.raises(TypeError):
        Event(*values)


@pytest.mark.parametrize(
    ("error", "parent"),
    [
        (payinbox.VerificationError, payinbox.PayinboxError),
        (payinbox.MissingSignatureError, payinbox.VerificationError),
        (payinbox.InvalidSignatureError, payinbox.VerificationError),
        (payinbox.TimestampError, payinbox.VerificationError),
        (payinbox.PayloadError, payinbox.PayinboxError),
    ],
)
def test_error_hierarchy(error, parent):
    assert issubclass(error, parent)
    assert error.http_status == 400


def test_payload_error_is_not_a_verification_error():
    assert not issubclass(payinbox.PayloadError, payinbox.VerificationError)
