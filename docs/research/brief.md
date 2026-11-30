# payinbox — research brief (2026-11-30)

Merged from two research passes (official provider docs; GitHub/PyPI survey). Facts marked **unverified** could not be confirmed from an official source.

## Decision

Build it, from scratch, as a small Python library. No Python package verifies Razorpay + Cashfree + PhonePe webhooks together, and nothing in any language combines verify + race-safe dedup + normalisation + forward-only status tracking + reconcile. The nearest projects are two young single-author TypeScript packages (`india-webhooks`, `verihook`). Do not wrap the official SDKs: they are heavy, take `str` not bytes, and two compare signatures with `==`. Each verifier is about ten lines of stdlib `hmac`/`hashlib`.

Honest pitch: "the webhook inbox for Indian payment gateways in Python/FastAPI", not "nothing like this exists".

## Design rules that follow from the research

1. Verify on raw bytes, parse JSON from those same bytes only after verification, compare with `hmac.compare_digest`. Accept only `bytes`/`bytearray`; a parsed dict must never be "verified".
2. Derive the dedupe key from **signed body fields**, not from `x-razorpay-event-id` or Cashfree's `x-idempotency-key`: those headers are outside the signature. Expose the header value separately as `delivery_id`.
3. Dedupe is two-phase: `claim` (state `processing`, owner token, short lease) → `commit` (state `done`, long retention, default 72 h) or `release` on handler failure. Commit/release are token-checked so a stale worker cannot touch a newer claim.
   - duplicate of a `done` event → HTTP 200, handler not run
   - duplicate of an unexpired `processing` event → HTTP 409, so the provider retries later
   - expired `processing` lease → may be re-claimed
   - store errors are not swallowed → 5xx, provider retries
4. Always answer **200** on success (Cashfree retries until exactly 200).
5. Accept a list of secrets per provider (Razorpay retries old events with the old secret after rotation).
6. Amounts are integer paise in the normalised event. Cashfree sends rupees as decimals: parse JSON with `parse_float=Decimal`, never float.
7. The status tracker only moves forward and must allow `failed → authorized → captured` (Razorpay late authorisation, up to 3 days) and out-of-order arrival. Track per payment.
8. PhonePe webhooks are weakly authenticated (see below). Mark them `body_authenticated=False` and document that a payment must be confirmed through the order-status API before it is treated as paid.
9. Keep the raw parsed payload on the normalised event; parse leniently (unknown fields ignored).
10. Timestamp tolerance is configurable and the clock is injectable for tests.

## Provider facts

### Razorpay
- Header `X-Razorpay-Signature` = `hex(HMAC_SHA256(key=webhook_secret, msg=raw_body))`. Key is the webhook secret, not the API key secret.
- Header `x-razorpay-event-id`: unique per event; **not signed**. Body has no event id. Body top-level keys: `entity`, `account_id`, `event`, `contains`, `payload`, `created_at` (unix seconds).
- At-least-once delivery, order not guaranteed, respond 2xx within 5 s, retries with backoff for 24 h.
- No timestamp header → no timestamp replay check. Replay defence is dedupe retention ≥ 24 h plus the status tracker.
- Payloads:
  - `payment.authorized` / `payment.captured` / `payment.failed`: `payload.payment.entity.{id, order_id, amount, currency, status, captured, created_at}`; failed adds `error_code`, `error_description`, `error_reason`.
  - `order.paid`: `payload.order.entity.{id, amount, amount_paid, status}` plus `payload.payment.entity`. A successful payment produces both `payment.captured` and `order.paid`.
  - `refund.created` / `refund.processed` / `refund.failed`: `payload.refund.entity.{id, payment_id, amount, currency, status}` plus `payload.payment.entity`.
- Amounts: integer paise.
- Reconcile: `GET https://api.razorpay.com/v1/orders/{order_id}/payments`, HTTP Basic `key_id:key_secret` → `{entity:"collection", count, items:[payment…]}`; item `status` ∈ `created | authorized | captured | refunded | failed`.
- Late authorisation: a payment with no bank response is `failed` after 10 min, but can become `authorized` within 3 days.
- Official SDK test vector: `razorpay-python/tests/test_client_utility.py::test_verify_webhook_signature`, expected signature `d60e67fd884556c045e9be7dad57903e33efc7172c17c6e3ef77db42d2b366e9` (payload fixture not copied here; generate our own vectors with stdlib).
- Docs: https://razorpay.com/docs/webhooks/validate-test/ · https://razorpay.com/docs/webhooks/best-practices/ · https://razorpay.com/docs/webhooks/payloads/payments/ · https://razorpay.com/docs/api/orders/fetch-payments/ · https://razorpay.com/docs/payments/payments/late-authorization/

### Cashfree Payments (PG)
- Headers `x-webhook-signature`, `x-webhook-timestamp`. Signature = `base64(HMAC_SHA256(key=client_secret, msg=timestamp + raw_body))`, **no separator** (matches the official SDK; the docs' pseudocode shows a dot, which is wrong).
- Other headers (2025-01-01 and later): `x-webhook-version`, `x-webhook-attempt`, `x-idempotency-key` (docs also call it `x-idempotency-header`; read both). Not signed.
- Timestamp unit **unverified**; the docs sample has 13 digits → milliseconds. Detect by length. Whether retries get a fresh timestamp is **unverified**, so the tolerance check must be configurable and **off by default** (retries arrive at 2, 10 and 30 min).
- Payloads (same across versions): top-level `type`, `event_time`.
  - `PAYMENT_SUCCESS_WEBHOOK` / `PAYMENT_FAILED_WEBHOOK` / `PAYMENT_USER_DROPPED_WEBHOOK`: `data.order.{order_id, order_amount}`, `data.payment.{cf_payment_id, payment_status, payment_amount, payment_currency, payment_time}`.
  - `REFUND_STATUS_WEBHOOK`: `data.refund.{refund_id, cf_refund_id, order_id, cf_payment_id, refund_amount, refund_currency, refund_status}`. Only `SUCCESS` seen in samples.
- Amounts: rupees, decimal with up to two places (`170.00`).
- Retries until it gets exactly 200.
- Reconcile: `GET https://api.cashfree.com/pg/orders/{order_id}/payments` (sandbox `https://sandbox.cashfree.com/pg/…`), headers `x-api-version`, `x-client-id`, `x-client-secret` → bare JSON array; `payment_status` ∈ `SUCCESS | NOT_ATTEMPTED | FAILED | USER_DROPPED | VOID | CANCELLED | PENDING`.
- Docs: https://www.cashfree.com/docs/payments/online/webhooks/signature-verification · https://www.cashfree.com/docs/api-reference/payments/latest/payments/webhooks · https://www.cashfree.com/docs/api-reference/payments/latest/payments/get-payments-for-order

### PhonePe (Standard Checkout v2)
- "SHA" mode (the only mode the official Python SDK implements): `Authorization` header = `sha256("username:password")` hex, using the credentials configured for the webhook. **The body is not signed** and the header is the same on every request. Letter case / prefix **unverified** → strip and compare case-insensitively.
- "HMAC" mode (headers `x-phonepe-checksum-key-id`, `x-phonepe-checksum-signature`) is under-documented (algorithm, encoding and signed bytes not stated). **Out of scope for v1.**
- Legacy v1 `X-VERIFY` callbacks: official pages no longer load. **Out of scope.**
- Events: `checkout.order.completed`, `checkout.order.failed`, `pg.refund.completed`, `pg.refund.failed`. Use `event` (not deprecated `type`) and `payload.state` (`COMPLETED`, `FAILED`, `PENDING`).
  - Order events: `payload.{orderId, merchantId, merchantOrderId, state, amount, paymentDetails[]}`; each detail `{paymentMode, transactionId, timestamp, amount, state, errorCode}`.
  - Refund events: `payload.{refundId, merchantRefundId, amount, state, timestamp}`.
- Amounts: integer paise.
- No event-id header, no timestamp header.
- Reconcile: `GET https://api.phonepe.com/apis/pg/checkout/v2/order/{merchantOrderId}/status?details=true` (sandbox `https://api-preprod.phonepe.com/apis/pg-sandbox/checkout/v2/order/{merchantOrderId}/status`), header `Authorization: O-Bearer <token>` (OAuth token obtained separately) → `state` ∈ `PENDING | FAILED | COMPLETED`, `amount`, `paymentDetails[]`.
- Docs: https://developer.phonepe.com/payment-gateway/website-integration/standard-checkout/api-integration/api-reference/webhook · …/api-reference/order-status

## Dedupe key recipe (signed fields only)

- Razorpay: `event` + primary entity id (`payment.id`, `refund.id` or `order.id`) + `created_at`
- Cashfree: `type` + `cf_payment_id` + `event_time`; for refunds `type` + `cf_refund_id` + `refund_status` + `event_time`
- PhonePe: `event` + `orderId`/`refundId` + `state` (nothing is signed; best effort)

Stored key: `sha256("{provider}:{…}")`.

## FastAPI notes

- In an `async` dependency take `request: Request` and call `await request.body()` (Starlette caches it). Do not read the stream first and do not use a Pydantic body model on the route.
- Dependencies with `yield` see the route's exception, which is where release-on-failure belongs.

## References worth reading (design only; do not depend on them)

- `standard-webhooks` Python lib (`libraries/python/standardwebhooks/webhooks.py`): bytes handling, verify/sign symmetry, test layout.
- `stripe-python` `stripe/_webhook.py`: verify/parse split, error carrying header and payload, public signing helper for tests.
- `verihook` `src/core/dedupe.ts`, `redis-dedupe.ts`: claim/commit/release with token-checked Lua.
- `ionelmc/python-redis-lock`: `SET NX EX` + owner-checked Lua release.
- `modern-python/sqlalchemy-inbox`: `claim(...) -> bool` API and concurrency test.
- Packaging: `hynek/stamina` (`pyproject.toml`, trusted-publishing workflow); `hynek/svcs` `src/svcs/fastapi.py` (optional framework submodule).

## Open questions (cannot be settled without live traffic)

- Cashfree: timestamp unit, whether retries re-sign, whether `x-idempotency-key` is stable across retries.
- Razorpay: whether a retry's body is byte-identical to the first delivery.
- PhonePe: `Authorization` casing/prefix; HMAC mode details.
- The name `payinbox` has not been checked against PyPI.
