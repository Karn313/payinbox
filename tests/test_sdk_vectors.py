"""The gateways' own SDK test vectors, checked against payinbox.

These are inputs the official SDKs assert on in their test suites, so passing
them means payinbox accepts what the vendor's code accepts.
"""

from pathlib import Path

import pytest

from payinbox import (
    Event,
    EventKind,
    InvalidSignatureError,
    PaymentStatus,
    PhonePe,
    Razorpay,
)

# razorpay-python (MIT): tests/mocks/fake_payment_authorized_webhook.json, the
# body of tests/test_client_utility.py::test_verify_webhook_signature. The
# file is kept byte for byte, since the signature covers the raw bytes.
RAZORPAY_SDK_BODY = (
    Path(__file__).parent / "fixtures" / "razorpay_sdk_webhook.json"
).read_bytes()
RAZORPAY_SDK_SECRET = "key_secret"
RAZORPAY_SDK_SIGNATURE = (
    "d60e67fd884556c045e9be7dad57903e33efc7172c17c6e3ef77db42d2b366e9"
)

# phonepe-pg-sdk-python (Apache-2.0): tests/test_validate_callback.py passes
# this header for username "username" and password "password".
PHONEPE_SDK_HEADER = "bc842c31a9e54efe320d30d948be61291f3ceee4766e36ab25fa65243cd76e0e"
PHONEPE_SDK_BODY = b"""{
  "event": "checkout.order.completed",
  "payload": {
    "merchantId": "MID",
    "merchantOrderId": "MO1af83fb6",
    "orderId": "OMO2403041556072639596105",
    "state": "COMPLETED",
    "amount": 10001,
    "expireAt": 1709548387262,
    "paymentDetails": [
      {
        "transactionId": "OM2403041556097829596189",
        "paymentMode": "UPI_INTENT",
        "timestamp": 1709547969783,
        "amount": 10001,
        "state": "COMPLETED"
      }
    ]
  }
}"""


def test_razorpay_sdk_vector_verifies_and_parses():
    event = Razorpay(RAZORPAY_SDK_SECRET).construct_event(
        RAZORPAY_SDK_BODY, {"X-Razorpay-Signature": RAZORPAY_SDK_SIGNATURE}
    )
    assert isinstance(event, Event)
    assert event.kind is EventKind.PAYMENT
    assert event.event_type == "payment.authorized"
    assert event.payment_id == "pay_6koWN7bvxujzxM"
    assert event.order_id == "order_100000000order"
    assert (event.amount, event.currency) == (1000000, "INR")
    # The SDK's fixture pairs a payment.authorized event with a captured
    # entity; the status comes from the entity.
    assert event.payment_status is PaymentStatus.CAPTURED


def test_razorpay_sdk_vector_fails_with_another_secret():
    with pytest.raises(InvalidSignatureError):
        Razorpay("secret").verify(
            RAZORPAY_SDK_BODY, {"X-Razorpay-Signature": RAZORPAY_SDK_SIGNATURE}
        )


def test_phonepe_sdk_header_is_accepted():
    provider = PhonePe([("username", "password")])
    event = provider.construct_event(
        PHONEPE_SDK_BODY, {"Authorization": PHONEPE_SDK_HEADER}
    )
    assert event.payment_id == "OMO2403041556072639596105"
    assert event.order_id == "MO1af83fb6"
    assert event.amount == 10001
    assert event.payment_status is PaymentStatus.CAPTURED
    # The SDK's fixtures use 13-digit epoch values: milliseconds.
    assert event.occurred_at.year == 2024


def test_phonepe_sdk_header_is_rejected_for_other_credentials():
    with pytest.raises(InvalidSignatureError):
        PhonePe([("username", "other")]).verify(
            PHONEPE_SDK_BODY, {"Authorization": PHONEPE_SDK_HEADER}
        )
