"""Frozen signature vectors.

The expected values are literals computed once, outside the library, with the
standard library command noted beside each. Never regenerate them by calling
the code under test.
"""

# RFC 4231, test case 2 (HMAC-SHA256): a published vector we did not make up.
RFC4231_KEY = "Jefe"
RFC4231_MESSAGE = b"what do ya want for nothing?"
RFC4231_HEX = "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
# base64.b64encode(bytes.fromhex(RFC4231_HEX))
RFC4231_BASE64 = "W9zBRr9gdU5qBCQmCJV1x1oAPwidJzmDnexYuWTsOEM="

RAZORPAY_SECRET = "whsec_test_razorpay_current"
RAZORPAY_BODY = (
    b'{"entity":"event","account_id":"acc_Hn1ukn2d32Fqww",'
    b'"event":"payment.captured","contains":["payment"],'
    b'"payload":{"payment":{"entity":{"id":"pay_QxK2mNp4L9aBc1",'
    b'"entity":"payment","amount":50000,"currency":"INR","status":"captured",'
    b'"order_id":"order_QxJ9aBc1D5eFg8","captured":true,"error_code":null,'
    b'"error_description":null,"created_at":1700000000}}},'
    b'"created_at":1700000005}'
)
# hmac.new(RAZORPAY_SECRET.encode(), RAZORPAY_BODY, "sha256").hexdigest()
RAZORPAY_SIGNATURE = "6c60584b5b9a09bc4ccb153bc7bae73f1ea41ab48536b5ef7a0f3c322bc84fb6"
# hashlib.sha256(
#     b"razorpay:payment.captured|pay_QxK2mNp4L9aBc1|1700000005").hexdigest()
RAZORPAY_DEDUPE_KEY = "233baaca01ff86164ee31bd7fcb717aaad814921a69dc19e4bad4947709a6a69"

CASHFREE_SECRET = "cfsk_ma_test_cashfree_current"
CASHFREE_TIMESTAMP = "1700000000000"
CASHFREE_BODY = (
    b'{"data":{"order":{"order_id":"order_1001","order_amount":170.00,'
    b'"order_currency":"INR"},"payment":{"cf_payment_id":1453002795,'
    b'"payment_status":"SUCCESS","payment_amount":170.00,'
    b'"payment_currency":"INR","payment_time":"2023-11-15T03:43:18+05:30"}},'
    b'"event_time":"2023-11-15T03:43:20+05:30",'
    b'"type":"PAYMENT_SUCCESS_WEBHOOK"}'
)
# base64.b64encode(hmac.new(CASHFREE_SECRET.encode(),
#     CASHFREE_TIMESTAMP.encode() + CASHFREE_BODY, "sha256").digest())
CASHFREE_SIGNATURE = "lPlkdDny76CcajSisvcL+JzUPZE/GDlRMGn7Ndb+m1c="
# hashlib.sha256(b"cashfree:PAYMENT_SUCCESS_WEBHOOK|1453002795|"
#     b"2023-11-15T03:43:20+05:30").hexdigest()
CASHFREE_DEDUPE_KEY = "79360c9d3f773154fd39642aede126e55d459ec6dab9dcd692c9bcfe342419af"
# The sample refund with cf_refund_id 7001 and refund_status SUCCESS:
# hashlib.sha256(b"cashfree:REFUND_STATUS_WEBHOOK|7001|SUCCESS|"
#     b"2023-11-15T03:43:20+05:30").hexdigest()
CASHFREE_REFUND_DEDUPE_KEY = (
    "99185feed44cb21eb0446d78101d5b55139b210d99dfac94d08f537455e9c41c"
)

PHONEPE_USERNAME = "merchant_webhook_user"
PHONEPE_PASSWORD = "merchant_webhook_pass_1"
# hashlib.sha256(b"merchant_webhook_user:merchant_webhook_pass_1").hexdigest()
PHONEPE_AUTHORIZATION = (
    "aeb86a311db0efb3208c1a47fb9fe4318fc7391cc14c632c51f55467b3143342"
)
PHONEPE_BODY = (
    b'{"event":"checkout.order.completed","payload":{'
    b'"orderId":"OMO2311150343201234567890","merchantId":"MERCHANTUAT",'
    b'"merchantOrderId":"merchant-order-1001","state":"COMPLETED",'
    b'"amount":50000,"paymentDetails":[{"paymentMode":"UPI_QR",'
    b'"transactionId":"OM2311150343201234567890","timestamp":1700000000000,'
    b'"amount":50000,"state":"COMPLETED","errorCode":null}]}}'
)
# hashlib.sha256(b"phonepe:checkout.order.completed|"
#     b"OMO2311150343201234567890|COMPLETED").hexdigest()
PHONEPE_DEDUPE_KEY = "27bd79b9f20bd4d8df136abec6dbfecdfb65f2f267bc98e287915de29b50d2b6"

# Unknown events are keyed on "<provider>:<event type>|<sha256 hex of the body>".
# For each body below, with digest = hashlib.sha256(BODY).hexdigest():
# hashlib.sha256(b"razorpay:invoice.paid|" + digest.encode()).hexdigest()
RAZORPAY_UNKNOWN_BODY = (
    b'{"event": "invoice.paid", "payload": {}, "created_at": 1700000000}'
)
RAZORPAY_UNKNOWN_DEDUPE_KEY = (
    "d7df98d908e79ea37755109234406c16c1d199144264a9c1b2e426b79bc4048e"
)
# hashlib.sha256(b"cashfree:SETTLEMENT_WEBHOOK|" + digest.encode()).hexdigest()
CASHFREE_UNKNOWN_BODY = b'{"type": "SETTLEMENT_WEBHOOK", "data": {"amount": 170.5}}'
CASHFREE_UNKNOWN_DEDUPE_KEY = (
    "a19abbfc3673c6c81fb3884609ea410097e8a328788d4e5c00652c419b775f50"
)
# hashlib.sha256(b"phonepe:subscription.paused|" + digest.encode()).hexdigest()
PHONEPE_UNKNOWN_BODY = (
    b'{"event": "subscription.paused", "payload": {"state": "PAUSED"}}'
)
PHONEPE_UNKNOWN_DEDUPE_KEY = (
    "1386e9932cfa6c04957f5e9d12fb5f274bd65f9bebcaf9fbb9aedc23c36e7478"
)
