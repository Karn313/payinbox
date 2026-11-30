"""Cashfree: signature verification, timestamp tolerance and the mapping table."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest
import vectors

from payinbox import (
    EventKind,
    InvalidSignatureError,
    MissingSignatureError,
    PayloadError,
    PaymentStatus,
    RefundStatus,
    TimestampError,
)
from payinbox.providers import Cashfree, Provider
from payinbox.providers.cashfree import PAYMENT_STATUS, sign_headers
from payinbox.samples import EVENT_TYPES, sample_payload

SECRET = vectors.CASHFREE_SECRET
BODY = vectors.CASHFREE_BODY
HEADERS = {
    "x-webhook-signature": vectors.CASHFREE_SIGNATURE,
    "x-webhook-timestamp": vectors.CASHFREE_TIMESTAMP,
}
IDS = {"payment_id": 9001, "order_id": "order_1", "refund_id": 7001}
SAMPLE_EVENT_TIME = "2023-11-15T03:43:20+05:30"
SAMPLE_TIME = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
NOW = 1700000000


def construct(payload, **extra_headers):
    """Sign a payload the way Cashfree would and run it through the provider."""
    body = json.dumps(payload).encode()
    headers = {**sign_headers(body, SECRET), **extra_headers}
    return Cashfree(SECRET).construct_event(body, headers)


def contains_float(value):
    if isinstance(value, dict):
        return any(contains_float(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_float(item) for item in value)
    return isinstance(value, float)


# --- signature -------------------------------------------------------------


def test_is_a_provider():
    assert isinstance(Cashfree(SECRET), Provider)
    assert Cashfree.name == "cashfree"


def test_rfc4231_vector_proves_timestamp_and_body_are_joined_without_a_separator():
    # "what" + " do ya want for nothing?" is the RFC message only if nothing
    # is put between the timestamp and the body.
    assert b"what" + b" do ya want for nothing?" == vectors.RFC4231_MESSAGE
    headers = {
        "x-webhook-signature": vectors.RFC4231_BASE64,
        "x-webhook-timestamp": "what",
    }
    Cashfree(vectors.RFC4231_KEY).verify(b" do ya want for nothing?", headers)


def test_frozen_vector_verifies():
    Cashfree(SECRET).verify(BODY, HEADERS)


def test_sign_headers_reproduces_the_frozen_vector():
    signed = sign_headers(BODY, SECRET, timestamp=vectors.CASHFREE_TIMESTAMP)
    assert signed == HEADERS


def test_sign_headers_defaults_to_the_current_time_in_milliseconds():
    headers = sign_headers(BODY, SECRET)
    assert len(headers["x-webhook-timestamp"]) == 13
    Cashfree(SECRET, tolerance_seconds=60).verify(BODY, headers)


def test_header_names_are_case_insensitive():
    headers = {
        "X-Webhook-Signature": vectors.CASHFREE_SIGNATURE,
        "X-Webhook-Timestamp": vectors.CASHFREE_TIMESTAMP,
    }
    Cashfree(SECRET).verify(BODY, headers)


def test_second_secret_verifies():
    Cashfree(["cfsk_new", SECRET]).verify(BODY, HEADERS)


def test_wrong_secret_is_rejected():
    with pytest.raises(InvalidSignatureError):
        Cashfree("cfsk_other").verify(BODY, HEADERS)


def test_one_flipped_body_byte_is_rejected():
    tampered = BODY.replace(b'"payment_amount":170.00', b'"payment_amount":970.00')
    assert len(tampered) == len(BODY)
    with pytest.raises(InvalidSignatureError):
        Cashfree(SECRET).verify(tampered, HEADERS)


def test_changed_timestamp_is_rejected():
    headers = {**HEADERS, "x-webhook-timestamp": "1700000000001"}
    with pytest.raises(InvalidSignatureError):
        Cashfree(SECRET).verify(BODY, headers)


def test_reserialised_json_is_rejected():
    reserialised = json.dumps(json.loads(BODY)).encode()
    assert json.loads(reserialised) == json.loads(BODY)
    assert reserialised != BODY
    with pytest.raises(InvalidSignatureError):
        Cashfree(SECRET).verify(reserialised, HEADERS)


@pytest.mark.parametrize("missing", ["x-webhook-signature", "x-webhook-timestamp"])
def test_missing_header_is_rejected(missing):
    headers = {name: value for name, value in HEADERS.items() if name != missing}
    with pytest.raises(MissingSignatureError):
        Cashfree(SECRET).verify(BODY, headers)


def test_non_ascii_signature_is_rejected_not_a_crash():
    headers = {**HEADERS, "x-webhook-signature": "sïgnature"}
    with pytest.raises(InvalidSignatureError):
        Cashfree(SECRET).verify(BODY, headers)


@pytest.mark.parametrize("body", [BODY.decode(), json.loads(BODY)])
def test_body_must_be_bytes(body):
    with pytest.raises(TypeError):
        Cashfree(SECRET).verify(body, HEADERS)
    with pytest.raises(TypeError):
        Cashfree(SECRET).construct_event(body, HEADERS)


@pytest.mark.parametrize("header", ["x-webhook-signature", "x-webhook-timestamp"])
def test_lone_surrogate_header_is_rejected_not_a_crash(header):
    headers = {**HEADERS, header: "\udcff"}
    with pytest.raises(InvalidSignatureError):
        Cashfree(SECRET).verify(BODY, headers)


def test_empty_secret_list_is_rejected():
    with pytest.raises(ValueError):
        Cashfree([])


@pytest.mark.parametrize("secrets", ["", [""], [SECRET, ""]])
def test_empty_secret_is_rejected(secrets):
    with pytest.raises(ValueError):
        Cashfree(secrets)


# --- timestamp tolerance ---------------------------------------------------


def test_tolerance_is_off_by_default():
    # The frozen timestamp is years old and still verifies.
    Cashfree(SECRET).verify(BODY, HEADERS)


@pytest.mark.parametrize("timestamp", ["1700000000", "1700000000000"])
@pytest.mark.parametrize("drift", [-300, 0, 300])
def test_timestamp_within_tolerance(timestamp, drift):
    headers = sign_headers(BODY, SECRET, timestamp=timestamp)
    provider = Cashfree(SECRET, tolerance_seconds=300, clock=lambda: NOW + drift)
    provider.verify(BODY, headers)


@pytest.mark.parametrize("timestamp", ["1700000000", "1700000000000"])
@pytest.mark.parametrize("drift", [-301, 301])
def test_timestamp_outside_tolerance(timestamp, drift):
    headers = sign_headers(BODY, SECRET, timestamp=timestamp)
    provider = Cashfree(SECRET, tolerance_seconds=300, clock=lambda: NOW + drift)
    with pytest.raises(TimestampError):
        provider.verify(BODY, headers)


def test_timestamp_that_is_not_a_number_fails_only_when_tolerance_is_on():
    headers = sign_headers(BODY, SECRET, timestamp="soon")
    Cashfree(SECRET).verify(BODY, headers)
    with pytest.raises(TimestampError):
        Cashfree(SECRET, tolerance_seconds=300, clock=lambda: NOW).verify(BODY, headers)


def test_timestamp_too_large_for_a_float_is_a_timestamp_error():
    headers = sign_headers(BODY, SECRET, timestamp="9" * 400)
    with pytest.raises(TimestampError):
        Cashfree(SECRET, tolerance_seconds=300, clock=lambda: NOW).verify(BODY, headers)


def test_signature_is_checked_before_the_timestamp():
    headers = {**HEADERS, "x-webhook-signature": vectors.RFC4231_BASE64}
    provider = Cashfree(SECRET, tolerance_seconds=300, clock=lambda: NOW + 9999)
    with pytest.raises(InvalidSignatureError):
        provider.verify(BODY, headers)


# --- mapping table ---------------------------------------------------------


def test_frozen_vector_parses_rupees_to_paise_without_floats():
    event = Cashfree(SECRET).construct_event(BODY, HEADERS)
    assert event.provider == "cashfree"
    assert event.kind is EventKind.PAYMENT
    assert event.event_type == "PAYMENT_SUCCESS_WEBHOOK"
    assert event.payment_id == "1453002795"
    assert event.order_id == "order_1001"
    assert event.amount == 17000
    assert type(event.amount) is int
    assert event.currency == "INR"
    assert event.payment_status is PaymentStatus.CAPTURED
    assert event.occurred_at == SAMPLE_TIME
    assert event.dedupe_key == vectors.CASHFREE_DEDUPE_KEY
    assert event.delivery_id is None
    assert event.body_authenticated is True
    assert event.raw["data"]["payment"]["payment_amount"] == Decimal("170.00")
    assert not contains_float(event.raw)


PAYMENT = {
    "kind": EventKind.PAYMENT,
    "payment_id": "9001",
    "order_id": "order_1",
    "refund_id": None,
    "refund_status": None,
}
ROWS = {
    "PAYMENT_SUCCESS_WEBHOOK": {
        **PAYMENT,
        "payment_status": PaymentStatus.CAPTURED,
        "error_code": None,
        "error_description": None,
    },
    "PAYMENT_FAILED_WEBHOOK": {
        **PAYMENT,
        "payment_status": PaymentStatus.FAILED,
        "error_code": "TRANSACTION_DECLINED",
        "error_description": "Payment was not completed",
    },
    "PAYMENT_USER_DROPPED_WEBHOOK": {
        **PAYMENT,
        "payment_status": PaymentStatus.FAILED,
        "error_code": "TRANSACTION_DECLINED",
        "error_description": "Payment was not completed",
    },
    "REFUND_STATUS_WEBHOOK": {
        "kind": EventKind.REFUND,
        "payment_id": "9001",
        "order_id": "order_1",
        "refund_id": "7001",
        "payment_status": None,
        "refund_status": RefundStatus.PROCESSED,
        "error_code": None,
        "error_description": None,
    },
}


def test_rows_cover_every_sample_event():
    assert set(ROWS) == set(EVENT_TYPES["cashfree"])


@pytest.mark.parametrize("event_type", ROWS)
def test_mapping_table(event_type):
    event = construct(sample_payload("cashfree", event_type, **IDS))
    expected = {
        "provider": "cashfree",
        "event_type": event_type,
        "amount": 17050,
        "currency": "INR",
        "occurred_at": SAMPLE_TIME,
        "delivery_id": None,
        "body_authenticated": True,
        **ROWS[event_type],
    }
    actual = {name: getattr(event, name) for name in expected}
    assert actual == expected
    assert not contains_float(event.raw)


def test_payment_status_map():
    assert PAYMENT_STATUS == {
        "PENDING": PaymentStatus.PENDING,
        "NOT_ATTEMPTED": PaymentStatus.PENDING,
        "FAILED": PaymentStatus.FAILED,
        "USER_DROPPED": PaymentStatus.FAILED,
        "CANCELLED": PaymentStatus.FAILED,
        "VOID": PaymentStatus.FAILED,
        "SUCCESS": PaymentStatus.CAPTURED,
    }


@pytest.mark.parametrize(
    ("status", "expected"), [*PAYMENT_STATUS.items(), ("SOMETHING_NEW", None)]
)
def test_payment_status_comes_from_the_payment(status, expected):
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    payload["data"]["payment"]["payment_status"] = status
    assert construct(payload).payment_status is expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("SUCCESS", RefundStatus.PROCESSED),
        ("PENDING", RefundStatus.PENDING),
        ("CANCELLED", RefundStatus.FAILED),
        ("SOMETHING_NEW", None),
    ],
)
def test_refund_status(status, expected):
    payload = sample_payload("cashfree", "REFUND_STATUS_WEBHOOK")
    payload["data"]["refund"]["refund_status"] = status
    event = construct(payload)
    assert event.refund_status is expected
    assert event.payment_status is None


def test_string_ids_are_kept_as_strings():
    ids = {"payment_id": "cfp_1", "refund_id": "cfr_1"}
    event = construct(sample_payload("cashfree", "REFUND_STATUS_WEBHOOK", **ids))
    assert (event.payment_id, event.refund_id) == ("cfp_1", "cfr_1")


def test_missing_optional_fields_are_none():
    payload = {
        "type": "PAYMENT_SUCCESS_WEBHOOK",
        "event_time": SAMPLE_EVENT_TIME,
        "data": {"payment": {"cf_payment_id": 1}, "error_details": None},
    }
    event = construct(payload)
    assert event.payment_id == "1"
    assert event.order_id is None
    assert event.amount is None
    assert event.payment_status is None
    assert event.error_code is None


@pytest.mark.parametrize(
    ("event_time", "expected"),
    [
        ("2023-11-14T22:13:20Z", SAMPLE_TIME),
        ("2023-11-14T22:13:20+00:00", SAMPLE_TIME),
        ("2023-11-15T03:43:20+05:30", SAMPLE_TIME),
        # No offset: the instant is unknowable, so it is not guessed.
        ("2023-11-14T22:13:20", None),
        ("yesterday", None),
        (1700000000, None),
    ],
)
def test_occurred_at(event_time, expected):
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    payload["event_time"] = event_time
    assert construct(payload).occurred_at == expected


def test_unknown_event():
    body = vectors.CASHFREE_UNKNOWN_BODY
    event = Cashfree(SECRET).construct_event(body, sign_headers(body, SECRET))
    assert event.kind is EventKind.UNKNOWN
    assert event.event_type == "SETTLEMENT_WEBHOOK"
    assert event.dedupe_key == vectors.CASHFREE_UNKNOWN_DEDUPE_KEY
    assert event.payment_status is None
    assert event.refund_status is None
    assert event.raw == {
        "type": "SETTLEMENT_WEBHOOK",
        "data": {"amount": Decimal("170.5")},
    }


# --- dedupe key and delivery id --------------------------------------------


@pytest.mark.parametrize(
    "header",
    ["x-idempotency-key", "x-idempotency-header", "X-Idempotency-Key"],
)
def test_either_idempotency_header_is_the_delivery_id(header):
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    assert construct(payload, **{header: "idem_1"}).delivery_id == "idem_1"


def test_idempotency_key_wins_over_idempotency_header():
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    headers = {"x-idempotency-header": "second", "x-idempotency-key": "first"}
    assert construct(payload, **headers).delivery_id == "first"


def test_unsigned_headers_are_not_part_of_the_dedupe_key():
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    body = json.dumps(payload).encode()
    first = Cashfree(SECRET).construct_event(
        body,
        {**sign_headers(body, SECRET, timestamp="1"), "x-idempotency-key": "a"},
    )
    second = Cashfree(SECRET).construct_event(
        body,
        {**sign_headers(body, SECRET, timestamp="2"), "x-idempotency-key": "b"},
    )
    assert first.dedupe_key == second.dedupe_key


def test_refund_dedupe_key_is_the_frozen_literal():
    event = construct(sample_payload("cashfree", "REFUND_STATUS_WEBHOOK", **IDS))
    assert event.dedupe_key == vectors.CASHFREE_REFUND_DEDUPE_KEY


def test_refund_dedupe_key_changes_with_the_refund_status():
    # One refund can report PENDING and then SUCCESS with the same event_time.
    pending = sample_payload("cashfree", "REFUND_STATUS_WEBHOOK")
    pending["data"]["refund"]["refund_status"] = "PENDING"
    success = sample_payload("cashfree", "REFUND_STATUS_WEBHOOK")
    assert construct(pending).dedupe_key != construct(success).dedupe_key


@pytest.mark.parametrize(
    ("event_type", "primary_id"),
    [("PAYMENT_SUCCESS_WEBHOOK", "payment_id"), ("REFUND_STATUS_WEBHOOK", "refund_id")],
)
def test_dedupe_key_changes_with_the_primary_id(event_type, primary_id):
    first = construct(sample_payload("cashfree", event_type, **{primary_id: 1}))
    second = construct(sample_payload("cashfree", event_type, **{primary_id: 2}))
    assert first.dedupe_key != second.dedupe_key


def test_dedupe_key_changes_with_the_event_time():
    payload = sample_payload("cashfree", "PAYMENT_SUCCESS_WEBHOOK")
    later = {**payload, "event_time": "2023-11-15T03:53:20+05:30"}
    assert construct(payload).dedupe_key != construct(later).dedupe_key


# --- bad payloads with a valid signature -----------------------------------


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"\xff\xfe"])
def test_body_that_is_not_a_json_object(body):
    with pytest.raises(PayloadError):
        Cashfree(SECRET).construct_event(body, sign_headers(body, SECRET))


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {}, "event_time": SAMPLE_EVENT_TIME},
        {"type": "PAYMENT_SUCCESS_WEBHOOK", "event_time": SAMPLE_EVENT_TIME},
        {"type": "PAYMENT_SUCCESS_WEBHOOK", "data": {"payment": {}}, "event_time": "t"},
        {"type": "PAYMENT_SUCCESS_WEBHOOK", "data": {"payment": {"cf_payment_id": 1}}},
        {"type": "REFUND_STATUS_WEBHOOK", "data": {"refund": {}}, "event_time": "t"},
        {"type": "REFUND_STATUS_WEBHOOK", "data": [], "event_time": "t"},
    ],
)
def test_known_event_missing_required_fields(payload):
    with pytest.raises(PayloadError):
        construct(payload)


def test_amount_with_more_than_two_decimals_is_a_payload_error():
    body = BODY.replace(b'"payment_amount":170.00', b'"payment_amount":170.005')
    with pytest.raises(PayloadError):
        Cashfree(SECRET).construct_event(body, sign_headers(body, SECRET))


@pytest.mark.parametrize("amount", [b"1e9999999999", b"true"])
def test_amount_that_is_not_a_rupee_amount_is_a_payload_error(amount):
    body = BODY.replace(b'"payment_amount":170.00', b'"payment_amount":' + amount)
    assert body != BODY
    with pytest.raises(PayloadError):
        Cashfree(SECRET).construct_event(body, sign_headers(body, SECRET))


def test_refund_amount_that_is_a_bool_is_a_payload_error():
    payload = sample_payload("cashfree", "REFUND_STATUS_WEBHOOK")
    payload["data"]["refund"]["refund_amount"] = True
    with pytest.raises(PayloadError):
        construct(payload)


@pytest.mark.parametrize(
    ("event_type", "entity", "field"),
    [
        ("PAYMENT_SUCCESS_WEBHOOK", "payment", "cf_payment_id"),
        ("REFUND_STATUS_WEBHOOK", "refund", "cf_refund_id"),
    ],
)
def test_null_primary_id_is_a_payload_error(event_type, entity, field):
    payload = sample_payload("cashfree", event_type)
    payload["data"][entity][field] = None
    with pytest.raises(PayloadError):
        construct(payload)
