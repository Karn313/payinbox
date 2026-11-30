"""Razorpay: signature verification and the event mapping table."""

import json
from datetime import datetime, timezone

import pytest
import vectors

from payinbox import (
    EventKind,
    InvalidSignatureError,
    MissingSignatureError,
    PayloadError,
    PaymentStatus,
    RefundStatus,
)
from payinbox.providers import Provider, Razorpay
from payinbox.providers.razorpay import PAYMENT_STATUS, sign_headers
from payinbox.samples import EVENT_TYPES, sample_payload

SECRET = vectors.RAZORPAY_SECRET
BODY = vectors.RAZORPAY_BODY
HEADERS = {"x-razorpay-signature": vectors.RAZORPAY_SIGNATURE}
IDS = {"payment_id": "pay_1", "order_id": "order_1", "refund_id": "rfnd_1"}
SAMPLE_TIME = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)


def construct(payload, **extra_headers):
    """Sign a payload the way Razorpay would and run it through the provider."""
    body = json.dumps(payload).encode()
    headers = {**sign_headers(body, SECRET), **extra_headers}
    return Razorpay(SECRET).construct_event(body, headers)


# --- signature -------------------------------------------------------------


def test_is_a_provider():
    assert isinstance(Razorpay(SECRET), Provider)
    assert Razorpay.name == "razorpay"


def test_rfc4231_vector_verifies():
    headers = {"x-razorpay-signature": vectors.RFC4231_HEX}
    Razorpay(vectors.RFC4231_KEY).verify(vectors.RFC4231_MESSAGE, headers)


def test_frozen_vector_verifies():
    Razorpay(SECRET).verify(BODY, HEADERS)


def test_sign_headers_reproduces_the_frozen_vector():
    assert sign_headers(BODY, SECRET) == HEADERS


def test_bytearray_body_verifies():
    Razorpay(SECRET).verify(bytearray(BODY), HEADERS)


def test_header_name_is_case_insensitive():
    headers = {"X-Razorpay-Signature": vectors.RAZORPAY_SIGNATURE}
    Razorpay(SECRET).verify(BODY, headers)


def test_second_secret_verifies():
    Razorpay(["whsec_new", SECRET]).verify(BODY, HEADERS)


def test_wrong_secret_is_rejected():
    with pytest.raises(InvalidSignatureError):
        Razorpay("whsec_other").verify(BODY, HEADERS)


def test_one_flipped_body_byte_is_rejected():
    tampered = BODY.replace(b'"amount":50000', b'"amount":50001')
    assert len(tampered) == len(BODY)
    with pytest.raises(InvalidSignatureError):
        Razorpay(SECRET).verify(tampered, HEADERS)


def test_reserialised_json_is_rejected():
    reserialised = json.dumps(json.loads(BODY)).encode()
    assert json.loads(reserialised) == json.loads(BODY)
    assert reserialised != BODY
    with pytest.raises(InvalidSignatureError):
        Razorpay(SECRET).verify(reserialised, HEADERS)


def test_missing_header_is_rejected():
    with pytest.raises(MissingSignatureError):
        Razorpay(SECRET).verify(BODY, {})


def test_non_ascii_signature_is_rejected_not_a_crash():
    with pytest.raises(InvalidSignatureError):
        Razorpay(SECRET).verify(BODY, {"x-razorpay-signature": "sïgnature"})


@pytest.mark.parametrize("body", [BODY.decode(), json.loads(BODY)])
def test_body_must_be_bytes(body):
    with pytest.raises(TypeError):
        Razorpay(SECRET).verify(body, HEADERS)
    with pytest.raises(TypeError):
        Razorpay(SECRET).construct_event(body, HEADERS)


def test_lone_surrogate_signature_is_rejected_not_a_crash():
    with pytest.raises(InvalidSignatureError):
        Razorpay(SECRET).verify(BODY, {"x-razorpay-signature": "\udcff"})


def test_empty_secret_list_is_rejected():
    with pytest.raises(ValueError):
        Razorpay([])


@pytest.mark.parametrize("secrets", ["", [""], [SECRET, ""]])
def test_empty_secret_is_rejected(secrets):
    # An empty HMAC key is one anybody can sign with.
    with pytest.raises(ValueError):
        Razorpay(secrets)


def test_construct_event_reads_the_headers_once():
    class CountingHeaders(dict):
        reads = 0

        def items(self):
            self.reads += 1
            return super().items()

    headers = CountingHeaders(HEADERS)
    Razorpay(SECRET).construct_event(BODY, headers)
    assert headers.reads == 1


def test_construct_event_verifies_before_parsing():
    with pytest.raises(InvalidSignatureError):
        Razorpay(SECRET).construct_event(b"not json", HEADERS)


# --- mapping table ---------------------------------------------------------


def test_frozen_vector_parses():
    event = Razorpay(SECRET).construct_event(BODY, HEADERS)
    assert event.provider == "razorpay"
    assert event.kind is EventKind.PAYMENT
    assert event.event_type == "payment.captured"
    assert event.payment_id == "pay_QxK2mNp4L9aBc1"
    assert event.order_id == "order_QxJ9aBc1D5eFg8"
    assert event.amount == 50000
    assert event.currency == "INR"
    assert event.payment_status is PaymentStatus.CAPTURED
    # The top-level created_at, not the payment entity's.
    assert event.occurred_at == datetime(2023, 11, 14, 22, 13, 25, tzinfo=timezone.utc)
    assert event.dedupe_key == vectors.RAZORPAY_DEDUPE_KEY
    assert event.delivery_id is None
    assert event.body_authenticated is True
    assert event.raw == json.loads(BODY)


PAYMENT = {
    "kind": EventKind.PAYMENT,
    "payment_id": "pay_1",
    "order_id": "order_1",
    "refund_id": None,
    "refund_status": None,
    "error_code": None,
    "error_description": None,
}
REFUND = {
    "kind": EventKind.REFUND,
    "payment_id": "pay_1",
    "order_id": "order_1",
    "refund_id": "rfnd_1",
}
ROWS = {
    "payment.authorized": {
        **PAYMENT,
        "payment_status": PaymentStatus.AUTHORIZED,
    },
    "payment.captured": {
        **PAYMENT,
        "payment_status": PaymentStatus.CAPTURED,
    },
    "payment.failed": {
        **PAYMENT,
        "payment_status": PaymentStatus.FAILED,
        "error_code": "BAD_REQUEST_ERROR",
        "error_description": "Payment failed",
    },
    "order.paid": {
        **PAYMENT,
        "kind": EventKind.ORDER,
        "payment_status": PaymentStatus.CAPTURED,
    },
    "refund.created": {
        **REFUND,
        "payment_status": PaymentStatus.CAPTURED,
        "refund_status": RefundStatus.PENDING,
    },
    "refund.processed": {
        **REFUND,
        "payment_status": PaymentStatus.REFUNDED,
        "refund_status": RefundStatus.PROCESSED,
    },
    "refund.failed": {
        **REFUND,
        "payment_status": PaymentStatus.CAPTURED,
        "refund_status": RefundStatus.FAILED,
    },
}


def test_rows_cover_every_sample_event():
    assert set(ROWS) == set(EVENT_TYPES["razorpay"])


@pytest.mark.parametrize("event_type", ROWS)
def test_mapping_table(event_type):
    payload = sample_payload("razorpay", event_type, **IDS)
    event = construct(payload)
    expected = {
        "provider": "razorpay",
        "event_type": event_type,
        "amount": 50000,
        "currency": "INR",
        "occurred_at": SAMPLE_TIME,
        "delivery_id": None,
        "body_authenticated": True,
        "raw": payload,
        **ROWS[event_type],
    }
    actual = {name: getattr(event, name) for name in expected}
    assert actual == expected


def test_order_paid_amount_is_the_amount_paid():
    payload = sample_payload("razorpay", "order.paid")
    payload["payload"]["order"]["entity"].update(amount=50000, amount_paid=20000)
    assert construct(payload).amount == 20000


def test_refund_amount_is_the_refund_amount():
    payload = sample_payload("razorpay", "refund.processed")
    payload["payload"]["refund"]["entity"]["amount"] = 1200
    assert construct(payload).amount == 1200


def test_payment_status_map():
    assert PAYMENT_STATUS == {
        "created": PaymentStatus.PENDING,
        "failed": PaymentStatus.FAILED,
        "authorized": PaymentStatus.AUTHORIZED,
        "captured": PaymentStatus.CAPTURED,
        "refunded": PaymentStatus.REFUNDED,
    }


@pytest.mark.parametrize(
    ("status", "expected"), [*PAYMENT_STATUS.items(), ("something_new", None)]
)
def test_payment_status_comes_from_the_payment_entity(status, expected):
    payload = sample_payload("razorpay", "payment.captured")
    payload["payload"]["payment"]["entity"]["status"] = status
    assert construct(payload).payment_status is expected


def test_refund_without_a_payment_entity_says_nothing_about_the_payment():
    payload = sample_payload("razorpay", "refund.processed", **IDS)
    del payload["payload"]["payment"]
    event = construct(payload)
    assert event.payment_status is None
    assert event.order_id is None
    assert event.payment_id == "pay_1"
    assert event.refund_status is RefundStatus.PROCESSED


def test_unknown_event():
    payload = {"event": "invoice.paid", "payload": {}, "created_at": 1700000000}
    body = vectors.RAZORPAY_UNKNOWN_BODY
    assert json.loads(body) == payload
    event = Razorpay(SECRET).construct_event(body, sign_headers(body, SECRET))
    assert event.kind is EventKind.UNKNOWN
    assert event.event_type == "invoice.paid"
    assert event.dedupe_key == vectors.RAZORPAY_UNKNOWN_DEDUPE_KEY
    assert event.payment_status is None
    assert event.refund_status is None
    assert event.payment_id is None
    assert event.raw == payload


def test_unknown_events_with_different_bodies_have_different_keys():
    first = construct({"event": "invoice.paid", "payload": {"n": 1}})
    second = construct({"event": "invoice.paid", "payload": {"n": 2}})
    assert first.dedupe_key != second.dedupe_key


# --- dedupe key and delivery id --------------------------------------------


def test_event_id_header_is_reported_but_not_part_of_the_dedupe_key():
    payload = sample_payload("razorpay", "payment.captured")
    first = construct(payload, **{"X-Razorpay-Event-Id": "evt_first"})
    second = construct(payload, **{"X-Razorpay-Event-Id": "evt_second"})
    assert first.delivery_id == "evt_first"
    assert second.delivery_id == "evt_second"
    assert first.dedupe_key == second.dedupe_key


def test_unknown_event_reports_the_event_id_header():
    event = construct({"event": "invoice.paid"}, **{"x-razorpay-event-id": "evt_1"})
    assert event.delivery_id == "evt_1"


@pytest.mark.parametrize("field", ["event", "created_at"])
def test_dedupe_key_changes_with_each_signed_part(field):
    payload = sample_payload("razorpay", "payment.captured")
    changed = {**payload, field: {"event": "payment.failed", "created_at": 1}[field]}
    assert construct(payload).dedupe_key != construct(changed).dedupe_key


@pytest.mark.parametrize(
    ("event_type", "primary_id"),
    [
        ("payment.captured", "payment_id"),
        ("order.paid", "order_id"),
        ("refund.processed", "refund_id"),
    ],
)
def test_dedupe_key_changes_with_the_primary_id(event_type, primary_id):
    first = construct(sample_payload("razorpay", event_type, **{primary_id: "a"}))
    second = construct(sample_payload("razorpay", event_type, **{primary_id: "b"}))
    assert first.dedupe_key != second.dedupe_key


# --- bad payloads with a valid signature -----------------------------------


@pytest.mark.parametrize(
    "body",
    # The last is nested deeply enough to raise RecursionError in the parser.
    [b"not json", b"[1, 2]", b'"text"', b"\xff\xfe", b"[" * 200000],
    ids=["text", "array", "string", "not-utf8", "deep"],
)
def test_body_that_is_not_a_json_object(body):
    with pytest.raises(PayloadError):
        Razorpay(SECRET).construct_event(body, sign_headers(body, SECRET))


@pytest.mark.parametrize(
    "payload",
    [
        {"payload": {}, "created_at": 1},
        {"event": 7, "payload": {}, "created_at": 1},
        {"event": "payment.captured", "created_at": 1},
        {"event": "payment.captured", "payload": [], "created_at": 1},
        {"event": "payment.captured", "payload": {"payment": {}}, "created_at": 1},
        {"event": "order.paid", "payload": {"payment": {"entity": {"id": "p"}}}},
        {"event": "refund.created", "payload": {"refund": {"entity": {}}}},
        {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "p"}}}},
    ],
)
def test_known_event_missing_required_fields(payload):
    with pytest.raises(PayloadError):
        construct(payload)


@pytest.mark.parametrize(
    ("event_type", "entity", "field"),
    [
        ("payment.captured", "payment", "amount"),
        ("order.paid", "order", "amount_paid"),
        ("refund.processed", "refund", "amount"),
    ],
)
@pytest.mark.parametrize("amount", ["abc", "500", 500.5, True])
def test_amount_that_is_not_integer_paise_is_a_payload_error(
    event_type, entity, field, amount
):
    payload = sample_payload("razorpay", event_type)
    payload["payload"][entity]["entity"][field] = amount
    with pytest.raises(PayloadError):
        construct(payload)


@pytest.mark.parametrize(
    ("event_type", "entity"),
    [
        ("payment.captured", "payment"),
        ("order.paid", "order"),
        ("refund.processed", "refund"),
    ],
)
def test_null_primary_id_is_a_payload_error(event_type, entity):
    payload = sample_payload("razorpay", event_type)
    payload["payload"][entity]["entity"]["id"] = None
    with pytest.raises(PayloadError):
        construct(payload)


def test_sample_payload_rejects_what_it_does_not_know():
    with pytest.raises(ValueError):
        sample_payload("razorpay", "invoice.paid")
    with pytest.raises(ValueError):
        sample_payload("stripe", "payment.captured")
