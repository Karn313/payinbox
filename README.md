# payinbox

A webhook inbox for Razorpay, Cashfree and PhonePe, for Python and FastAPI.

![How payinbox handles a webhook: verify, claim, normalise, track](docs/demo.gif)

The gateways' own SDK helpers stop at checking a signature. payinbox does that
step on the raw request bytes and then handles what comes after it: it turns
each webhook into one `Event` shape, makes sure your handler runs once per
event even when the gateway delivers it several times or two deliveries race,
and gives you a forward-only status rule for webhooks that arrive out of
order. It also has small helpers to ask each gateway's API for an order's real
state, and a command-line tool that posts signed sample webhooks to the
endpoint you are building.

The core uses the standard library only. FastAPI, Redis, MongoDB and httpx are
optional extras. It is a small library, written to be read in one sitting. It
has not yet been run against live gateway traffic; see
[What is and is not verified](#what-is-and-is-not-verified).

## Install

payinbox is not on PyPI yet. Install it from a clone or from a git URL:

```
git clone https://github.com/Karn313/payinbox
cd payinbox
pip install ".[fastapi,redis]"
```

```
pip install "payinbox[fastapi,redis] @ git+https://github.com/Karn313/payinbox"
```

Python 3.10 or later. Pick the extras you need:

| Extra | Installs | Needed for |
|---|---|---|
| (none) | nothing | `payinbox`: providers, `Inbox`, `MemoryStore`, `advance` |
| `fastapi` | fastapi | `payinbox.fastapi.handle_webhook` |
| `redis` | redis | `payinbox.stores.redis.RedisStore` |
| `mongo` | pymongo 4.13 or later | `payinbox.stores.mongo.MongoStore` |
| `httpx` | httpx | `payinbox.reconcile` and the `payinbox` command |

## Quick start

Call `handle_webhook` from inside your own route, so the handler can use your
dependencies. `get_db` below stands for a dependency of your own.

```python
from fastapi import Depends, FastAPI, Request, Response
from redis.asyncio import Redis

from payinbox import Event, Inbox, PaymentStatus, Razorpay
from payinbox.fastapi import handle_webhook
from payinbox.stores.redis import RedisStore

app = FastAPI()
redis_client = Redis.from_url("redis://localhost:6379")
inbox = Inbox(Razorpay(["whsec_current", "whsec_previous"]), RedisStore(redis_client))


@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, db=Depends(get_db)) -> Response:
    async def on_event(event: Event) -> None:
        if event.payment_status is PaymentStatus.CAPTURED:
            await db.orders.update_one(
                {"_id": event.order_id}, {"$set": {"paid": True}}
            )

    return await handle_webhook(request, inbox, on_event)
```

Do not put a Pydantic body model on the route: the signature covers the raw
bytes, and `handle_webhook` reads them itself. It reads the whole body into
memory before it verifies anything, so cap the request body size at your proxy
or server.

Pass every secret that may still be in use. After a rotation Razorpay retries
old events signed with the old secret. An empty secret raises `ValueError`.

The other gateways use the same route with a different provider:

```python
from payinbox import Cashfree, PhonePe

cashfree = Cashfree("cashfree_client_secret")
phonepe = PhonePe([("webhook_username", "webhook_password")])
```

`Cashfree` also takes `tolerance_seconds=` to reject old timestamps. It is off
by default, because Cashfree retries for up to 30 minutes and it is not
documented whether a retry carries a new timestamp.

## Outcomes and HTTP responses

| What happened | Status | Body |
|---|---|---|
| Handler ran and the event is recorded as done | 200 | `{"status": "processed"}` |
| Event was already done; handler not run | 200 | `{"status": "duplicate"}` |
| Another delivery of the event is being handled now | 409 | `{"status": "in_progress"}` |
| Signature missing, wrong, or timestamp out of tolerance | 400 | `{"error": "MissingSignatureError"}`, `{"error": "InvalidSignatureError"}` or `{"error": "TimestampError"}` |
| Signature valid but the body is not usable | 400 | `{"error": "PayloadError"}` |
| Handler raised | 500 | whatever FastAPI answers; the exception propagates |
| Store raised | 500 | whatever FastAPI answers; the exception propagates |

The 409 makes the gateway retry later, by which time the first delivery has
finished. The reason for a 400 goes to the `payinbox.fastapi` logger and not to
the caller, who is unauthenticated.

Without FastAPI, `await inbox.process(body, headers, handler)` returns an
`Outcome` (`PROCESSED`, `DUPLICATE` or `IN_PROGRESS`) and raises
`VerificationError` or `PayloadError`. To verify and parse only, call
`provider.construct_event(body, headers)`. Both take the raw body as `bytes`;
a `str` or a parsed `dict` raises `TypeError`.

## Delivery guarantee

At-least-once. In the normal case the handler runs exactly once per event, but
it can run more than once, so it must be safe to repeat.

How an event is handled:

1. The request is verified and parsed. The dedupe key is a SHA-256 of fields
   from the body:
   - Razorpay: `event`, the primary id (the payment, order or refund id) and
     the top-level `created_at`.
   - Cashfree payments: `type`, `cf_payment_id` and `event_time`. Refunds:
     `type`, `cf_refund_id`, `refund_status` and `event_time`.
   - PhonePe: `event`, `orderId` (`refundId` for refunds) and `state`. There
     is no time in the key, and the body is not signed; see
     [PhonePe](#phonepe-the-body-is-not-authenticated).
   - An event type payinbox does not model: the type and a hash of the whole
     body.

   The gateways' event-id headers are not signed, so they are not used for
   the key; they are exposed as `Event.delivery_id`.
2. The store claims the key with a lease (`lease_seconds`, default 60).
3. The handler runs. If it raises or the request is cancelled, the claim is
   released and the next delivery runs the handler again. On cancellation the
   release is shielded, so it finishes in the background even when the
   request's task keeps being cancelled (Starlette's `BaseHTTPMiddleware`
   does this when the client disconnects). If the release itself fails, the
   claim is freed when the lease ends.
4. The claim is committed as done for `retention_seconds` (default 259200,
   which is 72 hours). Deliveries of the same event in that time get
   `duplicate`.

```python
inbox = Inbox(provider, store, lease_seconds=60, retention_seconds=259200)
```

Where "once" does not hold:

- **A handler that outlives its lease.** Once the lease ends, another delivery
  of the same event can claim it and run the handler a second time, possibly
  while the first is still running. The first run's commit then fails; a
  warning is logged on `payinbox.inbox` and the response is still 200. Set
  `lease_seconds` above your handler's worst case.
- **A store error during commit.** The handler has already run. The exception
  propagates (500) and the claim is not released, so retries get 409 until
  the lease ends, and then the handler runs again.
- **A delivery after retention ends.** The record is gone, so the handler
  runs again. Razorpay retries for 24 hours, which is inside the default.

Events of a type payinbox does not model have `kind` `EventKind.UNKNOWN`. The
handler still runs, and they are de-duplicated on a hash of the whole body.

## The `Event`

Every provider's webhook becomes the same frozen dataclass.

| Field | Type | Meaning |
|---|---|---|
| `provider` | `str` | `"razorpay"`, `"cashfree"` or `"phonepe"` |
| `kind` | `EventKind` | `PAYMENT`, `REFUND`, `ORDER` or `UNKNOWN` |
| `event_type` | `str` | The provider's own name, such as `payment.captured` |
| `dedupe_key` | `str` | SHA-256 hex built from body fields |
| `delivery_id` | `str \| None` | Unsigned event-id header; informational. Always `None` for PhonePe |
| `payment_id` | `str \| None` | The key for status tracking. PhonePe: `orderId` |
| `order_id` | `str \| None` | The id the reconcile helpers take. PhonePe: `merchantOrderId` |
| `refund_id` | `str \| None` | Set on refund events |
| `amount` | `int \| None` | Paise. On refund events, the refund amount |
| `currency` | `str \| None` | Always `None` for PhonePe |
| `payment_status` | `PaymentStatus \| None` | `PENDING`, `FAILED`, `AUTHORIZED`, `CAPTURED` or `REFUNDED` |
| `refund_status` | `RefundStatus \| None` | `PENDING`, `PROCESSED` or `FAILED` |
| `occurred_at` | `datetime \| None` | UTC |
| `error_code` | `str \| None` | |
| `error_description` | `str \| None` | |
| `body_authenticated` | `bool` | `False` for PhonePe |
| `raw` | `Mapping[str, Any]` | The parsed payload |

Notes:

- Cashfree sends rupees with decimals. They are parsed as `Decimal` and
  converted to paise exactly; an amount that is not a whole number of paise
  raises `PayloadError`.
- `payment_status` is `None` when the provider's value is not recognised.
  `REFUNDED` is set only when the provider itself says the payment is
  refunded, which only Razorpay does. Cashfree and PhonePe refund events set
  `refund_status` and leave `payment_status` as `None`.
- Event types that are modelled: Razorpay `payment.authorized`,
  `payment.captured`, `payment.failed`, `order.paid`, `refund.created`,
  `refund.processed`, `refund.failed`; Cashfree `PAYMENT_SUCCESS_WEBHOOK`,
  `PAYMENT_FAILED_WEBHOOK`, `PAYMENT_USER_DROPPED_WEBHOOK`,
  `REFUND_STATUS_WEBHOOK`; PhonePe `checkout.order.completed`,
  `checkout.order.failed`, `pg.refund.completed`, `pg.refund.failed`.

## PhonePe: the body is not authenticated

PhonePe's `Authorization` header is `sha256("username:password")`. It is the
same on every request and does not cover the body. Anyone who has seen one
request can send any body with it, and payinbox cannot tell. PhonePe events
therefore carry `body_authenticated=False`.

Do not treat a PhonePe payment as paid on the webhook alone. Ask PhonePe, and
**raise** when its answer does not confirm what the webhook claims:

```python
import httpx

from payinbox import Event
from payinbox.reconcile import PaymentSnapshot, phonepe_payments


class NotConfirmed(Exception):
    """PhonePe's status API does not say what the webhook says."""


async def confirm_with_phonepe(
    event: Event, client: httpx.AsyncClient, access_token: str
) -> PaymentSnapshot:
    if event.order_id is None:
        raise NotConfirmed("the webhook names no order")
    (order,) = await phonepe_payments(client, event.order_id, access_token=access_token)
    if order.status is not event.payment_status:
        raise NotConfirmed(f"PhonePe reports {order.status}")
    if order.payment_id != event.payment_id:
        raise NotConfirmed("the status API names a different PhonePe order")
    return order
```

Call it first in your handler for payment events (`event.kind` is
`EventKind.PAYMENT`) and act on the snapshot it returns, not on the webhook.
Also compare `order.amount` (paise) with the amount you expected for that
order. `access_token` is PhonePe's OAuth token; fetching it is up to you.
Refund events carry no `merchantOrderId`, so this recipe does not cover them.

The last check matters because the dedupe key uses the webhook's `orderId`
while the status API is asked about its `merchantOrderId`: without it, a forged
webhook could pair one order's id with another, already paid, order. It relies
on the status response carrying `orderId`, which PhonePe's docs imply but do
not spell out; if the field is absent the check fails and the handler raises.

The handler has to raise, not return quietly. The dedupe key is built from the
same unsigned body (`event`, `orderId`, `state`). If the handler returns, the
key is recorded as done, and the real webhook for that order and state is
answered `duplicate` for the next 72 hours and never reaches your handler.
That happens with a forged webhook, and also with a real one that arrived
before the status API caught up. Raising releases the claim, the response is
500, and PhonePe retries.

## Status tracker

Webhooks arrive late, twice and out of order. `advance` only ever moves a
payment's status up this ranking, so every arrival order ends in the same
status:

`PENDING` < `FAILED` < `AUTHORIZED` < `CAPTURED` < `REFUNDED`

`FAILED` ranks below `AUTHORIZED` because Razorpay can authorise a payment up
to three days after reporting it failed.

```python
from payinbox import PaymentStatus, advance

status = None
for incoming in (PaymentStatus.CAPTURED, PaymentStatus.FAILED):
    status = advance(status, incoming)
assert status is PaymentStatus.CAPTURED
```

`advance` is a pure function; storing the status is your job. Reading,
calling `advance` and writing back is not atomic. In MongoDB, put the rank in
the filter so the comparison and the write are one operation:

```python
from pymongo.errors import DuplicateKeyError

from payinbox import Event
from payinbox.tracker import RANK


async def record_status(payments, event: Event) -> bool:
    """Move the stored status forward. False if there was nothing to change."""
    if event.payment_id is None or event.payment_status is None:
        return False
    status = event.payment_status
    try:
        await payments.update_one(
            {"_id": event.payment_id, "rank": {"$lt": RANK[status]}},
            {"$set": {"status": status.value, "rank": RANK[status]}},
            upsert=True,
        )
    except DuplicateKeyError:
        # The payment is stored with an equal or higher rank, so the filter
        # matched nothing and the upsert's insert hit the existing _id.
        return False
    return True
```

## Reconcile

`payinbox.reconcile` asks the gateway what really happened to an order. You
own the `httpx.AsyncClient`.

```python
import httpx

from payinbox import PaymentStatus
from payinbox.reconcile import razorpay_payments


async def captured_payment_ids(order_id: str) -> list[str]:
    async with httpx.AsyncClient() as client:
        payments = await razorpay_payments(
            client, order_id, key_id="rzp_live_key", key_secret="rzp_live_secret"
        )
    return [p.payment_id for p in payments if p.status is PaymentStatus.CAPTURED]
```

| Function | Credentials | Returns |
|---|---|---|
| `razorpay_payments(client, order_id, *, key_id, key_secret)` | API key, HTTP Basic | one snapshot per payment attempt |
| `cashfree_payments(client, order_id, *, client_id, client_secret, api_version="2025-01-01", sandbox=False)` | client id and secret headers | one snapshot per payment attempt |
| `phonepe_payments(client, merchant_order_id, *, access_token, sandbox=False)` | `O-Bearer` token | a list of one order-level snapshot |

Each `PaymentSnapshot` has `provider`, `order_id`, `payment_id`, `status` (a
`PaymentStatus`), `amount` (paise), `currency` and `raw`.

Errors are not wrapped or retried. A non-2xx response raises
`httpx.HTTPStatusError`. A provider status that payinbox does not recognise
raises `PayloadError` instead of guessing, and so does a 200 response whose
body does not have the expected shape. An order id of `""`, `"."` or `".."`
raises `ValueError` before anything is sent, because it would change the
request path.

## Stores

A store implements three methods, `claim`, `commit` and `release`
(`payinbox.DedupeStore`). Three are included.

**`MemoryStore`** is a dict in one process. State is lost on restart and is
not shared between workers, so it is for development and tests only.

```python
from payinbox import MemoryStore

store = MemoryStore()
```

**`RedisStore`** keeps one key per event and uses the key's TTL as the lease
and the retention. Each operation is one Lua script on one key.

```python
from redis.asyncio import Redis

from payinbox.stores.redis import RedisStore

store = RedisStore(Redis.from_url("redis://localhost:6379"), prefix="payinbox:")
```

**`MongoStore`** keeps one document per event and claims it with an upsert.
Call `ensure_indexes()` once at startup; it creates a TTL index that removes
expired documents. That index is cleanup only, because every query compares
the expiry itself.

```python
from pymongo import AsyncMongoClient

from payinbox.stores.mongo import MongoStore

mongo = AsyncMongoClient("mongodb://localhost:27017")
store = MongoStore(mongo["shop"]["webhook_inbox"])


async def on_startup() -> None:
    await store.ensure_indexes()
```

`MongoStore` judges expiry by the application's clock, not the server's, so
your app servers need roughly synchronised clocks. A clock difference that is
small next to the lease does no harm.

## Command-line tool

`payinbox send` posts a signed sample webhook to your endpoint and checks the
answer. It needs the `httpx` extra. `python -m payinbox` is the same command.

A valid delivery; expects 200:

```
$ payinbox send razorpay --url http://localhost:8000/webhooks/razorpay --secret whsec_current
request 1: 200 processed
PASS: valid payment.authorized got 200
```

The same request twice, byte for byte; expects 200 then 200:

```
$ payinbox send cashfree --url http://localhost:8000/webhooks/cashfree --secret cashfree_client_secret --event REFUND_STATUS_WEBHOOK --variant duplicate
request 1: 200 processed
request 2: 200 duplicate
PASS: duplicate REFUND_STATUS_WEBHOOK got 200, 200
```

A tampered delivery; expects 400:

```
$ payinbox send phonepe --url http://localhost:8000/webhooks/phonepe --username webhook_username --password webhook_password --variant tampered
request 1: 400 InvalidSignatureError
PASS: tampered checkout.order.completed got 400
```

For Razorpay and Cashfree, `tampered` changes the body after signing it. For
PhonePe a changed body cannot be detected, so `tampered` sends a wrong
credential hash instead.

The exit code is 0 when the responses are the expected ones and 1 otherwise,
including when the request cannot be sent. Sample ids are random on every
run, so each run is a new event. `payinbox send PROVIDER --help` lists the
event types for `--event`.

## What is and is not verified

Verified by the test suite (Python 3.10, Windows):

- **Signatures**, against RFC 4231 test case 2, against vectors computed with
  the standard library outside payinbox, and against the gateways' own SDK
  test vectors: the webhook body and signature that `razorpay-python` asserts
  on, and the `Authorization` value that `phonepe-pg-sdk-python` asserts on
  (`tests/test_sdk_vectors.py`).
- **Parsing** of every modelled event type, from sample payloads shaped like
  the ones in the gateways' documentation.
- **The store contract** for every store. Without a server it runs against
  `MemoryStore`, fakeredis and a small fake Mongo collection; for those the
  "50 claims at once" test is not a real race, because nothing suspends.
- **The FastAPI responses** in the table above, and the command-line tool, in
  process over `httpx.ASGITransport`.

Verified against real servers on 30 November 2026 (Redis 7.4 and MongoDB 7.0
in Docker), with the commands in [Development](#development):

- **Redis**: the whole store contract, including lease expiry on the server's
  own clock and the Lua scripts on a real server.
- **MongoDB**: the whole store contract. The upsert claim is atomic under a
  real race, `ensure_indexes()` creates the TTL index, the TTL monitor removes
  an expired document, and BSON's millisecond datetimes do not disturb the
  expiry comparisons.
- **Real races** (`tests/test_real_servers.py`): claims for the same keys sent
  at once over four separate connections give exactly one winner per key, on
  both servers. Twenty deliveries of one webhook through `Inbox`, spread over
  four connections, run the handler once.
- **The tracker recipe** above, against MongoDB: in order, and with 96 writes
  racing over four connections, the highest status is what ends up stored.
- **The command-line tool over a real socket**: all three variants for all
  three gateways against an app served by uvicorn, with Redis and MongoDB
  behind it.

Not verified:

- **Live gateway traffic.** Everything about the gateways comes from their
  documentation and SDKs; no webhook from a real Razorpay, Cashfree or PhonePe
  account has been received yet. The open questions:
  - Cashfree: the unit of `x-webhook-timestamp`. A value of 13 or more
    digits is treated as milliseconds.
  - Cashfree: whether a retry is signed again with a new timestamp. This is
    why the tolerance check is off by default.
  - Cashfree: whether `x-idempotency-key` is the same across retries. It is
    not used for de-duplication.
  - Cashfree: the signature is over timestamp and body with no separator, as
    the official SDK does it; the documentation's pseudocode shows a dot.
  - Razorpay: whether a retry's body is byte-identical to the first
    delivery. Modelled events do not depend on it. Unknown event types are
    keyed on the body, so a differing retry would run the handler again.
  - PhonePe: whether a live `Authorization` value ever carries a prefix or
    upper-case hex. The SDK's own test value is bare lower-case hex; the
    last whitespace-separated token is compared case-insensitively.
- **Redis Cluster and replica sets.** The real-server runs used one Redis
  node and one standalone MongoDB node.
- **More than 100 webhooks in flight on one Redis client.** redis-py's
  connection pool allows 100 connections by default and raises beyond that,
  which the gateway sees as a 500 and retries. Raise `max_connections` if you
  expect that load.

The name `payinbox` was free on PyPI on 30 November 2026; it is not published
there yet.

Not supported: PhonePe's HMAC mode (`x-phonepe-checksum-*` headers), PhonePe's
legacy `X-VERIFY` callbacks, fetching PhonePe's OAuth token, synchronous
handlers, and frameworks other than FastAPI (use `Inbox.process` directly).

## Development

The tests import from `src/` directly, so the package does not need to be
installed:

```
pip install fastapi httpx redis "pymongo>=4.13" pytest pytest-asyncio "fakeredis[lua]" ruff
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

Tests that need a real server are skipped unless you point them at one:

```
docker run -d --name payinbox-redis -p 127.0.0.1:6379:6379 redis:7-alpine
docker run -d --name payinbox-mongo -p 127.0.0.1:27017:27017 mongo:7

export PAYINBOX_TEST_REDIS_URL=redis://127.0.0.1:6379/0
export PAYINBOX_TEST_MONGO_URL=mongodb://127.0.0.1:27017
python -m pytest -q
```

The Redis tests use a random key prefix and the MongoDB tests a random
collection in the `payinbox_test` database; both clean up after themselves.

The design and the research behind it are in `docs/plan.md` and
`docs/research/brief.md`.

## Licence

MIT. See `LICENSE`.
