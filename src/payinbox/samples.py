"""Sample webhook payloads, shaped like the providers' own, for tests and the CLI.

`json.dumps` a payload to get a body, then sign it with the provider's
`sign_headers` / `auth_headers`.
"""

from __future__ import annotations

from typing import Any

# One instant in each provider's format: 2023-11-14T22:13:20Z.
_UNIX_SECONDS = 1700000000
_UNIX_MILLISECONDS = 1700000000000
_ISO_TIME = "2023-11-15T03:43:20+05:30"

# What each Razorpay event says about the payment it belongs to.
_RAZORPAY_PAYMENT_STATUS = {
    "payment.authorized": "authorized",
    "payment.captured": "captured",
    "payment.failed": "failed",
    "order.paid": "captured",
    "refund.created": "captured",
    "refund.processed": "refunded",
    "refund.failed": "captured",
}

_CASHFREE_PAYMENT_STATUS = {
    "PAYMENT_SUCCESS_WEBHOOK": "SUCCESS",
    "PAYMENT_FAILED_WEBHOOK": "FAILED",
    "PAYMENT_USER_DROPPED_WEBHOOK": "USER_DROPPED",
}

_PHONEPE_STATE = {
    "checkout.order.completed": "COMPLETED",
    "checkout.order.failed": "FAILED",
    "pg.refund.completed": "COMPLETED",
    "pg.refund.failed": "FAILED",
}


def _razorpay(
    event_type: str,
    *,
    payment_id: str = "pay_SampleQ7xK2mNp4L",
    order_id: str = "order_SampleQ7xJ9aBc1D",
    refund_id: str = "rfnd_SampleQ7xM5eFg8H",
) -> dict[str, Any]:
    status = _RAZORPAY_PAYMENT_STATUS[event_type]
    failed = status == "failed"
    payment = {
        "id": payment_id,
        "entity": "payment",
        "amount": 50000,
        "currency": "INR",
        "status": status,
        "order_id": order_id,
        "captured": status in ("captured", "refunded"),
        "error_code": "BAD_REQUEST_ERROR" if failed else None,
        "error_description": "Payment failed" if failed else None,
        "error_reason": "payment_failed" if failed else None,
        "created_at": _UNIX_SECONDS,
    }
    payload: dict[str, Any] = {"payment": {"entity": payment}}
    if event_type == "order.paid":
        payload["order"] = {
            "entity": {
                "id": order_id,
                "entity": "order",
                "amount": 50000,
                "amount_paid": 50000,
                "currency": "INR",
                "status": "paid",
            }
        }
    elif event_type.startswith("refund."):
        payload["refund"] = {
            "entity": {
                "id": refund_id,
                "entity": "refund",
                "payment_id": payment_id,
                "amount": 50000,
                "currency": "INR",
                "status": event_type.removeprefix("refund."),
            }
        }
    return {
        "entity": "event",
        "account_id": "acc_SampleQ7xA0000",
        "event": event_type,
        "contains": list(payload),
        "payload": payload,
        "created_at": _UNIX_SECONDS,
    }


def _cashfree(
    event_type: str,
    *,
    payment_id: int | str = 1453002795,
    order_id: str = "order_sample_1001",
    refund_id: int | str = 11325632,
) -> dict[str, Any]:
    # Cashfree sends rupees with decimals, so these are deliberately not ints.
    if event_type == "REFUND_STATUS_WEBHOOK":
        data: dict[str, Any] = {
            "refund": {
                "refund_id": "refund_sample_1001",
                "cf_refund_id": refund_id,
                "order_id": order_id,
                "cf_payment_id": payment_id,
                "refund_amount": 170.5,
                "refund_currency": "INR",
                "refund_status": "SUCCESS",
            }
        }
    else:
        status = _CASHFREE_PAYMENT_STATUS[event_type]
        data = {
            "order": {"order_id": order_id, "order_amount": 170.5},
            "payment": {
                "cf_payment_id": payment_id,
                "payment_status": status,
                "payment_amount": 170.5,
                "payment_currency": "INR",
                "payment_time": _ISO_TIME,
            },
        }
        if status != "SUCCESS":
            data["error_details"] = {
                "error_code": "TRANSACTION_DECLINED",
                "error_description": "Payment was not completed",
            }
    return {"data": data, "event_time": _ISO_TIME, "type": event_type}


def _phonepe(
    event_type: str,
    *,
    payment_id: str = "OMO2311150343201234567890",
    order_id: str = "merchant-order-1001",
    refund_id: str = "OMR2311150343201234567890",
) -> dict[str, Any]:
    state = _PHONEPE_STATE[event_type]
    if event_type.startswith("pg.refund."):
        payload: dict[str, Any] = {
            "refundId": refund_id,
            "merchantRefundId": "merchant-refund-1001",
            "amount": 50000,
            "state": state,
            "timestamp": _UNIX_MILLISECONDS,
        }
    else:
        payload = {
            "orderId": payment_id,
            "merchantId": "SAMPLEMERCHANT",
            "merchantOrderId": order_id,
            "state": state,
            "amount": 50000,
            "paymentDetails": [
                {
                    "paymentMode": "UPI_QR",
                    "transactionId": "OM2311150343201234567890",
                    "timestamp": _UNIX_MILLISECONDS,
                    "amount": 50000,
                    "state": state,
                    "errorCode": "TXN_DECLINED" if state == "FAILED" else None,
                }
            ],
        }
    return {"event": event_type, "payload": payload}


_BUILDERS = {"razorpay": _razorpay, "cashfree": _cashfree, "phonepe": _phonepe}

EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "razorpay": tuple(_RAZORPAY_PAYMENT_STATUS),
    "cashfree": (*_CASHFREE_PAYMENT_STATUS, "REFUND_STATUS_WEBHOOK"),
    "phonepe": tuple(_PHONEPE_STATE),
}


def sample_payload(provider: str, event_type: str, **ids: Any) -> dict[str, Any]:
    """Return a sample webhook payload for one of `EVENT_TYPES[provider]`.

    `ids` may override `payment_id`, `order_id` and `refund_id`. For
    PhonePe these are `orderId`, `merchantOrderId` and `refundId`, the
    same way `Event` names them.
    """
    if event_type not in EVENT_TYPES.get(provider, ()):
        raise ValueError(f"no sample for {provider!r} event {event_type!r}")
    return _BUILDERS[provider](event_type, **ids)
