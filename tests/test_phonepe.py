"""PhonePe: credential-hash verification and the event mapping table."""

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
from payinbox.providers import PhonePe, Provider
from payinbox.providers.phonepe import PAYMENT_STATUS, auth_headers
from payinbox.samples import EVENT_TYPES, sample_payload

CREDENTIALS = [(vectors.PHONEPE_USERNAME, vectors.PHONEPE_PASSWORD)]
BODY = vectors.PHONEPE_BODY
HEADERS = {"authorization": vectors.PHONEPE_AUTHORIZATION}
IDS = {"payment_id": "OMO1", "order_id": "merchant-1", "refund_id": "OMR1"}
SAMPLE_TIME = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)


def construct(payload):
    body = json.dumps(payload).encode()
    return PhonePe(CREDENTIALS).construct_event(body, HEADERS)


# --- verification ----------------------------------------------------------


def test_is_a_provider():
    assert isinstance(PhonePe(CREDENTIALS), Provider)
    assert PhonePe.name == "phonepe"


def test_frozen_vector_verifies():
    PhonePe(CREDENTIALS).verify(BODY, HEADERS)


def test_auth_headers_reproduces_the_frozen_vector():
    assert auth_headers(*CREDENTIALS[0]) == HEADERS


@pytest.mark.parametrize(
    "value",
    [
        vectors.PHONEPE_AUTHORIZATION.upper(),
        f"SHA256 {vectors.PHONEPE_AUTHORIZATION}",
        f"Bearer  {vectors.PHONEPE_AUTHORIZATION.upper()} ",
    ],
)
def test_upper_case_and_prefixed_header_verify(value):
    PhonePe(CREDENTIALS).verify(BODY, {"Authorization": value})


def test_second_credential_pair_verifies():
    PhonePe([("new_user", "new_pass"), *CREDENTIALS]).verify(BODY, HEADERS)


@pytest.mark.parametrize(
    "credentials",
    [
        (vectors.PHONEPE_USERNAME, "wrong_pass"),
        ("wrong_user", vectors.PHONEPE_PASSWORD),
    ],
)
def test_wrong_credentials_are_rejected(credentials):
    with pytest.raises(InvalidSignatureError):
        PhonePe([credentials]).verify(BODY, HEADERS)


def test_plain_credentials_in_the_header_are_rejected():
    plain = f"{vectors.PHONEPE_USERNAME}:{vectors.PHONEPE_PASSWORD}"
    with pytest.raises(InvalidSignatureError):
        PhonePe(CREDENTIALS).verify(BODY, {"authorization": plain})


def test_modified_body_still_verifies():
    # The documented weakness, asserted on purpose: PhonePe does not sign the
    # body, so nothing here can notice the amount being changed.
    tampered = BODY.replace(b'"amount":50000', b'"amount":99999')
    assert tampered != BODY
    event = PhonePe(CREDENTIALS).construct_event(tampered, HEADERS)
    assert event.amount == 99999
    assert event.body_authenticated is False


@pytest.mark.parametrize("headers", [{}, {"authorization": ""}, {"authorization": " "}])
def test_missing_header_is_rejected(headers):
    with pytest.raises(MissingSignatureError):
        PhonePe(CREDENTIALS).verify(BODY, headers)


def test_non_ascii_header_is_rejected_not_a_crash():
    with pytest.raises(InvalidSignatureError):
        PhonePe(CREDENTIALS).verify(BODY, {"authorization": "sïgnature"})


@pytest.mark.parametrize("body", [BODY.decode(), json.loads(BODY)])
def test_body_must_be_bytes(body):
    with pytest.raises(TypeError):
        PhonePe(CREDENTIALS).verify(body, HEADERS)
    with pytest.raises(TypeError):
        PhonePe(CREDENTIALS).construct_event(body, HEADERS)


def test_lone_surrogate_header_is_rejected_not_a_crash():
    with pytest.raises(InvalidSignatureError):
        PhonePe(CREDENTIALS).verify(BODY, {"authorization": "\udcff"})


def test_empty_credentials_are_rejected():
    with pytest.raises(ValueError):
        PhonePe([])


@pytest.mark.parametrize(
    "credentials",
    [
        [("", "")],
        [("user", "")],
        [("", "pass")],
        [*CREDENTIALS, ("user", "")],
        # One bare pair instead of a list of pairs.
        ("ab", "cd"),
        ("user", "pass"),
        [("user",)],
        [("user", "pass", "extra")],
        [("user", None)],
        [(1, 2)],
        ["ab"],
    ],
)
def test_credentials_that_are_not_pairs_of_non_empty_strings_are_rejected(credentials):
    with pytest.raises(ValueError, match="pair"):
        PhonePe(credentials)


def test_a_pair_may_be_a_list():
    PhonePe([list(CREDENTIALS[0])]).verify(BODY, HEADERS)


def test_construct_event_verifies_before_parsing():
    with pytest.raises(InvalidSignatureError):
        PhonePe(CREDENTIALS).construct_event(b"not json", {"authorization": "0" * 64})


# --- mapping table ---------------------------------------------------------


def test_frozen_vector_parses():
    event = PhonePe(CREDENTIALS).construct_event(BODY, HEADERS)
    assert event.provider == "phonepe"
    assert event.kind is EventKind.PAYMENT
    assert event.event_type == "checkout.order.completed"
    assert event.payment_id == "OMO2311150343201234567890"
    assert event.order_id == "merchant-order-1001"
    assert event.amount == 50000
    assert event.payment_status is PaymentStatus.CAPTURED
    assert event.occurred_at == SAMPLE_TIME
    assert event.dedupe_key == vectors.PHONEPE_DEDUPE_KEY
    assert event.raw == json.loads(BODY)


ORDER = {
    "kind": EventKind.PAYMENT,
    "payment_id": "OMO1",
    "order_id": "merchant-1",
    "refund_id": None,
    "refund_status": None,
}
REFUND = {
    "kind": EventKind.REFUND,
    "payment_id": None,
    "order_id": None,
    "refund_id": "OMR1",
    "payment_status": None,
    "error_code": None,
}
ROWS = {
    "checkout.order.completed": {
        **ORDER,
        "payment_status": PaymentStatus.CAPTURED,
        "error_code": None,
    },
    "checkout.order.failed": {
        **ORDER,
        "payment_status": PaymentStatus.FAILED,
        "error_code": "TXN_DECLINED",
    },
    "pg.refund.completed": {
        **REFUND,
        "refund_status": RefundStatus.PROCESSED,
    },
    "pg.refund.failed": {
        **REFUND,
        "refund_status": RefundStatus.FAILED,
    },
}


def test_rows_cover_every_sample_event():
    assert set(ROWS) == set(EVENT_TYPES["phonepe"])


@pytest.mark.parametrize("event_type", ROWS)
def test_mapping_table(event_type):
    payload = sample_payload("phonepe", event_type, **IDS)
    event = construct(payload)
    expected = {
        "provider": "phonepe",
        "event_type": event_type,
        "amount": 50000,
        "currency": None,
        "occurred_at": SAMPLE_TIME,
        "delivery_id": None,
        "error_description": None,
        "body_authenticated": False,
        "raw": payload,
        **ROWS[event_type],
    }
    actual = {name: getattr(event, name) for name in expected}
    assert actual == expected


def test_payment_status_map():
    assert PAYMENT_STATUS == {
        "PENDING": PaymentStatus.PENDING,
        "FAILED": PaymentStatus.FAILED,
        "COMPLETED": PaymentStatus.CAPTURED,
    }


@pytest.mark.parametrize(
    ("state", "expected"), [*PAYMENT_STATUS.items(), ("SOMETHING_NEW", None)]
)
def test_payment_status_comes_from_the_payload_state(state, expected):
    payload = sample_payload("phonepe", "checkout.order.completed")
    payload["payload"]["state"] = state
    event = construct(payload)
    assert event.payment_status is expected
    assert event.refund_status is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("COMPLETED", RefundStatus.PROCESSED),
        ("FAILED", RefundStatus.FAILED),
        ("PENDING", RefundStatus.PENDING),
        ("SOMETHING_NEW", None),
    ],
)
def test_refund_status_comes_from_the_payload_state(state, expected):
    payload = sample_payload("phonepe", "pg.refund.completed")
    payload["payload"]["state"] = state
    event = construct(payload)
    assert event.refund_status is expected
    assert event.payment_status is None


def test_time_and_error_come_from_the_last_payment_attempt():
    payload = sample_payload("phonepe", "checkout.order.completed")
    first_attempt = {"timestamp": 1699999000000, "state": "FAILED", "errorCode": "OLD"}
    payload["payload"]["paymentDetails"].insert(0, first_attempt)
    event = construct(payload)
    assert event.occurred_at == SAMPLE_TIME
    assert event.error_code is None


@pytest.mark.parametrize("details", [None, [], "absent"])
def test_order_event_without_payment_details(details):
    payload = sample_payload("phonepe", "checkout.order.completed")
    if details == "absent":
        del payload["payload"]["paymentDetails"]
    else:
        payload["payload"]["paymentDetails"] = details
    event = construct(payload)
    assert event.occurred_at is None
    assert event.error_code is None
    assert event.payment_status is PaymentStatus.CAPTURED


def test_timestamp_that_is_not_a_number_gives_no_time():
    payload = sample_payload("phonepe", "pg.refund.completed")
    payload["payload"]["timestamp"] = "yesterday"
    assert construct(payload).occurred_at is None


def test_unknown_event():
    body = vectors.PHONEPE_UNKNOWN_BODY
    event = PhonePe(CREDENTIALS).construct_event(body, HEADERS)
    assert event.kind is EventKind.UNKNOWN
    assert event.event_type == "subscription.paused"
    assert event.dedupe_key == vectors.PHONEPE_UNKNOWN_DEDUPE_KEY
    assert event.payment_status is None
    assert event.refund_status is None
    assert event.body_authenticated is False


@pytest.mark.parametrize(
    ("event_type", "primary_id"),
    [("checkout.order.completed", "payment_id"), ("pg.refund.completed", "refund_id")],
)
def test_dedupe_key_changes_with_the_primary_id(event_type, primary_id):
    first = construct(sample_payload("phonepe", event_type, **{primary_id: "a"}))
    second = construct(sample_payload("phonepe", event_type, **{primary_id: "b"}))
    assert first.dedupe_key != second.dedupe_key


def test_dedupe_key_changes_with_the_event_type():
    completed = sample_payload("phonepe", "checkout.order.completed")
    failed = {**completed, "event": "checkout.order.failed"}
    assert construct(completed).dedupe_key != construct(failed).dedupe_key


def test_dedupe_key_changes_with_the_state():
    completed = sample_payload("phonepe", "checkout.order.completed")
    pending = sample_payload("phonepe", "checkout.order.completed")
    pending["payload"]["state"] = "PENDING"
    assert construct(completed).dedupe_key != construct(pending).dedupe_key


# --- bad payloads ----------------------------------------------------------


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"\xff\xfe"])
def test_body_that_is_not_a_json_object(body):
    with pytest.raises(PayloadError):
        PhonePe(CREDENTIALS).construct_event(body, HEADERS)


@pytest.mark.parametrize(
    "payload",
    [
        {"payload": {"orderId": "OMO1", "state": "COMPLETED"}},
        {"event": "checkout.order.completed"},
        {"event": "checkout.order.completed", "payload": {"state": "COMPLETED"}},
        {"event": "checkout.order.completed", "payload": {"orderId": "OMO1"}},
        {"event": "checkout.order.completed", "payload": "text"},
        {"event": "pg.refund.completed", "payload": {"state": "COMPLETED"}},
        {"event": "pg.refund.failed", "payload": {"refundId": "OMR1"}},
    ],
)
def test_known_event_missing_required_fields(payload):
    with pytest.raises(PayloadError):
        construct(payload)


@pytest.mark.parametrize("event_type", ["checkout.order.completed", "pg.refund.failed"])
@pytest.mark.parametrize("amount", ["abc", "500", 500.5, True])
def test_amount_that_is_not_integer_paise_is_a_payload_error(event_type, amount):
    payload = sample_payload("phonepe", event_type)
    payload["payload"]["amount"] = amount
    with pytest.raises(PayloadError):
        construct(payload)


@pytest.mark.parametrize(
    ("event_type", "field"),
    [("checkout.order.completed", "orderId"), ("pg.refund.completed", "refundId")],
)
def test_null_primary_id_is_a_payload_error(event_type, field):
    payload = sample_payload("phonepe", event_type)
    payload["payload"][field] = None
    with pytest.raises(PayloadError):
        construct(payload)
