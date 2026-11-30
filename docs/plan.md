# payinbox v1 design plan

Read `docs/research/brief.md` first for the provider facts and the ten design rules. This plan is the approved design; follow its names and signatures exactly so that chunks built separately fit together.

## Goal

A small, stdlib-only core that verifies, normalises and de-duplicates Razorpay, Cashfree and PhonePe webhooks. Thin optional layers add FastAPI, Redis, MongoDB, reconcile and a signing CLI. It must be small enough to read in one sitting.

## Environment facts (confirmed in the venv)

- Windows 11, Python 3.10.4. Run tools as `.venv/Scripts/python -m pytest` etc. from `D:\Project\payinbox`.
- Installed: fastapi 0.162.5 (Starlette 1.7.0), httpx 0.29, pytest, pytest-asyncio 1.5.0, redis 8.1 (redis-py), fakeredis with Lua (lupa 2.8), pymongo 4.18.3, ruff, hatchling. No Redis server, no MongoDB server, no Docker. Do not install new packages.
- `starlette.testclient` emits a deprecation warning with plain `httpx`. Tests use `httpx.AsyncClient(transport=httpx.ASGITransport(app=app))`, never `TestClient`.
- `editables` is not installed, so do not rely on `pip install -e .`. pytest gets `pythonpath = ["src"]`; manual runs set `PYTHONPATH=src`.
- Python 3.10 limits: no `StrEnum`, `datetime.UTC`, `typing.Self` or `asyncio.timeout`. Use `(str, Enum)` and `timezone.utc`.

## Clarifications to the brief's rules

- Store errors are not caught or wrapped: Redis/pymongo exceptions propagate and FastAPI returns 500. There is no `StoreError`.
- Unknown event types: dedupe key is `event_type + sha256(raw body)`; kind is `EventKind.UNKNOWN`; the handler still runs.
- `PaymentStatus.REFUNDED` is set only when the provider itself says the payment is refunded (Razorpay only). Cashfree and PhonePe refund events set `refund_status` and leave `payment_status` as `None`.
- `hmac.compare_digest` on `str` raises `TypeError` for non-ASCII input, so compare both sides as bytes; a non-ASCII signature header must give `InvalidSignatureError`, not a crash.
- Fields assumed beyond the brief are parsed leniently with `.get` (absent means `None`): Razorpay refund events' `payload.payment.entity.status`; Cashfree `data.error_details.{error_code, error_description}`; Cashfree `refund_status` values `PENDING`/`CANCELLED`; PhonePe order-status `orderId`.
- Signature and payload failures both return HTTP 400.
- For PhonePe, `Event.payment_id` is `payload.orderId` and `Event.order_id` is `merchantOrderId` (what reconcile takes).

## FastAPI integration: a helper called inside the user's own route

Chosen over a `yield` dependency (its exit code runs after the response is sent, so a commit failure could not become a 5xx), a route decorator (fragile signature rewriting) and a route factory (handler loses `Depends`).

```python
from fastapi import Depends, FastAPI, Request, Response
from payinbox import Event, Inbox, PaymentStatus, Razorpay
from payinbox.fastapi import handle_webhook
from payinbox.stores.redis import RedisStore

app = FastAPI()
inbox = Inbox(Razorpay(["whsec_current", "whsec_previous"]), RedisStore(redis_client))

@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, db=Depends(get_db)) -> Response:
    async def on_event(event: Event) -> None:
        if event.payment_status is PaymentStatus.CAPTURED:
            await db.orders.update_one({"_id": event.order_id}, {"$set": {"paid": True}})
    return await handle_webhook(request, inbox, on_event)
```

`Inbox.process` (the exact flow is load-bearing):

```python
async def process(self, body, headers, handler) -> Outcome:
    event = self.provider.construct_event(body, headers)      # raises VerificationError / PayloadError
    token = secrets.token_hex(16)
    state = await self.store.claim(event.dedupe_key, token, lease_seconds=self.lease_seconds)
    if state is ClaimState.DONE:        return Outcome.DUPLICATE
    if state is ClaimState.IN_PROGRESS: return Outcome.IN_PROGRESS
    try:
        await handler(event)
    except BaseException:               # includes CancelledError (client disconnect)
        await self.store.release(event.dedupe_key, token)
        raise
    if not await self.store.commit(event.dedupe_key, token, retention_seconds=self.retention_seconds):
        logger.warning("lease lost before commit; event may be processed again: %s", event.dedupe_key)
    return Outcome.PROCESSED
```

`handle_webhook` maps the result to HTTP:

| Result | HTTP |
|---|---|
| `PROCESSED` | 200 |
| `DUPLICATE` | 200, handler not run |
| `IN_PROGRESS` | 409 |
| `VerificationError`, `PayloadError` | 400 |
| Handler exception | released, re-raised, 500 |
| Store exception | propagates, 500 |

The guarantee is at-least-once: a handler that outlives its lease can run twice. Defaults are a 60 s lease and 72 h retention.

## Public API

Module layout under `src/payinbox/`:

| Module | Contents | Third-party imports |
|---|---|---|
| `errors.py` | exception hierarchy | none |
| `events.py` | `Event`, `EventKind`, `PaymentStatus`, `RefundStatus`, `rupees_to_paise` | none |
| `tracker.py` | `RANK`, `advance` | none |
| `providers/base.py` | `Provider` ABC, `load_json` | none |
| `providers/razorpay.py`, `cashfree.py`, `phonepe.py` | provider class, signing helper, `PAYMENT_STATUS` map | none |
| `samples.py` | `sample_payload(provider, event_type, **ids) -> dict` | none |
| `stores/base.py` | `ClaimState`, `DedupeStore` | none |
| `stores/memory.py` | `MemoryStore` | none |
| `stores/redis.py` | `RedisStore` | redis |
| `stores/mongo.py` | `MongoStore` | pymongo |
| `inbox.py` | `Inbox`, `Outcome` | none |
| `fastapi.py` | `handle_webhook` | fastapi |
| `reconcile.py` | `PaymentSnapshot`, three fetchers | httpx |
| `cli.py`, `__main__.py` | `main`, `run` | httpx |

`payinbox/__init__.py` re-exports only the stdlib-only names: `Inbox`, `Outcome`, `Event`, `EventKind`, `PaymentStatus`, `RefundStatus`, `Razorpay`, `Cashfree`, `PhonePe`, `MemoryStore`, `DedupeStore`, `ClaimState`, `advance`, and the errors. `providers/__init__.py` and `stores/__init__.py` must not import redis, pymongo, fastapi or httpx.

Signatures:

```python
# providers
class Provider(ABC):
    name: ClassVar[str]
    def verify(self, body: bytes, headers: Mapping[str, str]) -> None      # TypeError if body is not bytes/bytearray
    def construct_event(self, body: bytes, headers: Mapping[str, str]) -> Event   # verify, then _parse
    def _parse(self, body: bytes, headers: Mapping[str, str]) -> Event     # private: never on unverified bytes

Razorpay(secrets: str | Sequence[str])
Cashfree(secrets: str | Sequence[str], *, tolerance_seconds: float | None = None, clock: Callable[[], float] = time.time)
PhonePe(credentials: Sequence[tuple[str, str]])                            # (username, password) pairs

razorpay.sign_headers(body: bytes, secret: str) -> dict[str, str]
cashfree.sign_headers(body: bytes, secret: str, *, timestamp: str | None = None) -> dict[str, str]
phonepe.auth_headers(username: str, password: str) -> dict[str, str]

# inbox
Inbox(provider: Provider, store: DedupeStore, *, lease_seconds: float = 60, retention_seconds: float = 259200)
async Inbox.process(body, headers, handler: Callable[[Event], Awaitable[None]]) -> Outcome
class Outcome(str, Enum): PROCESSED, DUPLICATE, IN_PROGRESS

# fastapi
async handle_webhook(request: Request, inbox: Inbox, handler) -> JSONResponse

# tracker
RANK: Mapping[PaymentStatus, int]
advance(current: PaymentStatus | None, incoming: PaymentStatus) -> PaymentStatus

# reconcile (caller owns the httpx.AsyncClient; non-2xx goes through raise_for_status())
async razorpay_payments(client, order_id, *, key_id, key_secret) -> list[PaymentSnapshot]
async cashfree_payments(client, order_id, *, client_id, client_secret, api_version="2025-01-01", sandbox=False) -> list[PaymentSnapshot]
async phonepe_payments(client, merchant_order_id, *, access_token, sandbox=False) -> list[PaymentSnapshot]   # one order-level snapshot
PaymentSnapshot(provider, order_id, payment_id, status: PaymentStatus, amount: int | None, currency: str | None, raw)
```

Provider behaviour to pin:
- Header lookup is case-insensitive: lowercase the mapping once.
- A bare `str` secret is wrapped in a list; an empty list raises `ValueError`.
- Signing and verifying share one private `_signature()` function per provider.
- Cashfree checks the timestamp after the signature (the timestamp is signed). A value of 13 or more digits is treated as milliseconds. Tolerance is off (`None`) by default.
- PhonePe compares the last whitespace-separated token of `Authorization`, lowercased, against `sha256("user:pass")` hex.

Exceptions:

```
PayinboxError                      http_status = 400
├─ VerificationError               400
│   ├─ MissingSignatureError       400   required header absent
│   ├─ InvalidSignatureError       400   no secret matched
│   └─ TimestampError              400   Cashfree only, when tolerance is set
└─ PayloadError                    400   valid signature, but not JSON or a known event lacks required fields
```

Duplicates and in-progress are `Outcome` values, not exceptions.

## Dedupe store

```python
class ClaimState(str, Enum): ACQUIRED, IN_PROGRESS, DONE

class DedupeStore(Protocol):
    async def claim(self, key: str, token: str, *, lease_seconds: float) -> ClaimState
    async def commit(self, key: str, token: str, *, retention_seconds: float) -> bool
    async def release(self, key: str, token: str) -> bool
```

Contract, the same for all backends:
- The token is generated by `Inbox`; stores hold no policy.
- `commit` and `release` succeed only if the caller still holds an unexpired claim with that token.
- An expired `processing` or `done` record is re-claimable.

**MemoryStore** (`MemoryStore(clock=time.monotonic)`)
- A dict of `key -> (state, token, expires_at)`.
- The methods contain no `await`, so each is atomic on one event loop. There is deliberately no lock; a comment says why.
- Expired entries are dropped lazily on access. Documented as single-process, dev and test only.

**RedisStore** (`RedisStore(client: redis.asyncio.Redis, *, prefix="payinbox:")`)
- The value is `p:<token>` while processing and `d` when done. Lease and retention are the native key TTL (`PX = max(1, int(seconds * 1000))`).
- Three scripts registered with `client.register_script`. Each touches one key (cluster-safe) and returns integers (so `decode_responses` does not matter).

```lua
-- claim  KEYS[1]  ARGV: token, lease_ms      -> 1 acquired, 2 done, 0 in progress
if redis.call('SET', KEYS[1], 'p:' .. ARGV[1], 'NX', 'PX', ARGV[2]) then return 1 end
if redis.call('GET', KEYS[1]) == 'd' then return 2 end
return 0
-- commit KEYS[1]  ARGV: token, retention_ms  -> 1 / 0
if redis.call('GET', KEYS[1]) == 'p:' .. ARGV[1] then
  redis.call('SET', KEYS[1], 'd', 'PX', ARGV[2]); return 1 end
return 0
-- release KEYS[1] ARGV: token                -> 1 / 0
if redis.call('GET', KEYS[1]) == 'p:' .. ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
```

**MongoStore** (`MongoStore(collection: AsyncCollection, *, clock=lambda: datetime.now(timezone.utc))`)
- Document shape: `{_id: key, state, token, expires_at}`.
- `await store.ensure_indexes()` creates a TTL index on `expires_at` (`expireAfterSeconds=0`). Cleanup only; correctness never depends on the TTL monitor because every query compares `expires_at` itself.
- **claim:** `update_one({"_id": key, "expires_at": {"$lte": now}}, {"$set": {"state": "processing", "token": token, "expires_at": now + lease}}, upsert=True)`.
  - Matching an expired document is an atomic takeover: `ACQUIRED`.
  - If nothing matches, the upsert inserts (`ACQUIRED`). A live document makes the unique `_id` index raise `DuplicateKeyError`; then `find_one({"_id": key})` gives `DONE` if `state == "done"`, otherwise `IN_PROGRESS`. A document that vanished in between also maps to `IN_PROGRESS` (a safe 409).
- **commit:** `update_one({"_id": key, "token": token, "state": "processing", "expires_at": {"$gt": now}}, {"$set": {"state": "done", "expires_at": now + retention}, "$unset": {"token": ""}})`, returning `matched_count == 1`.
- **release:** `delete_one` with the same filter, returning `deleted_count == 1`.
- Uses the application clock, so app servers need roughly synchronised clocks (documented).

## Event model

```python
class EventKind(str, Enum):     PAYMENT, REFUND, ORDER, UNKNOWN
class PaymentStatus(str, Enum): PENDING, FAILED, AUTHORIZED, CAPTURED, REFUNDED
class RefundStatus(str, Enum):  PENDING, PROCESSED, FAILED

@dataclass(frozen=True, slots=True, kw_only=True)   # optional fields default to None
class Event:
    provider: str                         # "razorpay" | "cashfree" | "phonepe"
    kind: EventKind
    event_type: str                       # provider's own name, e.g. "payment.captured"
    dedupe_key: str                       # sha256 hex, signed fields only
    delivery_id: str | None               # unsigned header; informational
    payment_id: str | None                # tracker key
    order_id: str | None                  # always the id reconcile accepts
    refund_id: str | None
    amount: int | None                    # paise; refund amount on REFUND events
    currency: str | None
    payment_status: PaymentStatus | None  # what this event says about the payment
    refund_status: RefundStatus | None
    occurred_at: datetime | None          # UTC
    error_code: str | None
    error_description: str | None
    body_authenticated: bool              # False for PhonePe
    raw: Mapping[str, Any]
```

Enum values are the lowercase member names (`PaymentStatus.CAPTURED.value == "captured"`).

- `rupees_to_paise(value: Decimal | int | str) -> int` raises `TypeError` on `float` and `PayloadError` on more than two decimal places. It never rounds silently.
- `load_json(body: bytes) -> dict` uses `parse_float=Decimal`; raises `PayloadError` if the body is not a JSON object.
- `dedupe_key = sha256(f"{provider}:{parts joined by '|'}").hexdigest()`.

**Payment-status maps.** One dict per provider (`PAYMENT_STATUS` in each provider module), used by both webhooks and reconcile.

| Normalised | Razorpay `status` | Cashfree `payment_status` | PhonePe `state` |
|---|---|---|---|
| PENDING | `created` | `PENDING`, `NOT_ATTEMPTED` | `PENDING` |
| FAILED | `failed` | `FAILED`, `USER_DROPPED`, `CANCELLED`, `VOID` | `FAILED` |
| AUTHORIZED | `authorized` | none | none |
| CAPTURED | `captured` | `SUCCESS` | `COMPLETED` |
| REFUNDED | `refunded` | none | none |

An unrecognised value gives `payment_status=None`.

**Razorpay** (`delivery_id` = `x-razorpay-event-id`; `occurred_at` = top-level `created_at`; key parts = `event|primary id|created_at`)

| `event` | kind | payment_status | refund_status | ids and amount |
|---|---|---|---|---|
| `payment.authorized`, `.captured`, `.failed` | PAYMENT | map(`payment.entity.status`) | none | `payment.id`, `payment.order_id`, `payment.amount`, `currency`; failed adds `error_code`, `error_description` |
| `order.paid` | ORDER | map(`payment.entity.status`) | none | `order.id`, `payment.id`, `order.amount_paid`; primary id = order id |
| `refund.created` | REFUND | map(`payment.entity.status`) | PENDING | `refund.id`, `refund.payment_id`, `payment.order_id`, `refund.amount`; primary id = refund id |
| `refund.processed` | REFUND | same (REFUNDED only when Razorpay says so) | PROCESSED | same |
| `refund.failed` | REFUND | same | FAILED | same |
| anything else | UNKNOWN | none | none | key parts = `event|sha256(body)` |

**Cashfree** (`delivery_id` = `x-idempotency-key`, else `x-idempotency-header`; `occurred_at` = `event_time` via `fromisoformat` with `Z` handled, `None` on failure; key parts = `type|cf_payment_id|event_time` for payments and `type|cf_refund_id|refund_status|event_time` for refunds)

| `type` | kind | payment_status | refund_status | ids and amount |
|---|---|---|---|---|
| `PAYMENT_SUCCESS_WEBHOOK`, `PAYMENT_FAILED_WEBHOOK`, `PAYMENT_USER_DROPPED_WEBHOOK` | PAYMENT | map(`data.payment.payment_status`) | none | `str(cf_payment_id)`, `data.order.order_id`, `rupees_to_paise(payment_amount)`, `payment_currency` |
| `REFUND_STATUS_WEBHOOK` | REFUND | none | `SUCCESS` to PROCESSED, `PENDING` to PENDING, `CANCELLED` to FAILED, otherwise none | `str(cf_refund_id)`, `str(cf_payment_id)`, `order_id`, `rupees_to_paise(refund_amount)`, `refund_currency` |
| anything else | UNKNOWN | none | none | key parts = `type|sha256(body)` |

**PhonePe** (`delivery_id` is `None`; `body_authenticated=False`; `currency` is `None`; key parts = `event|orderId or refundId|state`)

| `event` | kind | payment_status | refund_status | ids and amount |
|---|---|---|---|---|
| `checkout.order.completed`, `checkout.order.failed` | PAYMENT | map(`payload.state`) | none | payment_id = `orderId`, order_id = `merchantOrderId`, `amount`; `occurred_at` and `error_code` from the last `paymentDetails` entry |
| `pg.refund.completed`, `pg.refund.failed` | REFUND | none | `COMPLETED` to PROCESSED, `FAILED` to FAILED, `PENDING` to PENDING | `refundId`, `amount`, `timestamp` |
| anything else | UNKNOWN | none | none | key parts = `event|sha256(body)` |

## Status tracker

`RANK = {PENDING: 0, FAILED: 1, AUTHORIZED: 2, CAPTURED: 3, REFUNDED: 4}`. `advance(current, incoming)` returns `incoming` if `current is None` or `RANK[incoming] > RANK[current]`, otherwise `current`. The caller detects a change with `new is not current`.

- Accepted: `failed -> authorized -> captured` (late authorisation), `failed -> captured`, `pending -> anything`, `authorized -> captured`, `captured -> refunded`, `authorized -> refunded`.
- No-ops: `captured -> failed`, `captured -> authorized`, `authorized -> failed`, `anything -> pending`, equal status.

Keyed by `event.payment_id`; persistence is the user's job. README shows an atomic Mongo recipe using `RANK`: `update_one({"_id": pid, "rank": {"$lt": RANK[new]}}, ...)`.

## Test strategy

**Signature vectors (`tests/vectors.py`)**
- External anchor: RFC 4231 test case 2. Key `Jefe`, message `what do ya want for nothing?`, HMAC-SHA256 `5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843`.
  - Razorpay: `verify()` accepts that body with that hex.
  - Cashfree: timestamp `"what"` plus body `b" do ya want for nothing?"` must verify against `base64(bytes.fromhex(<that hex>))`. This proves the no-separator concatenation against a published vector.
- Realistic vectors: one JSON body per provider stored as literal bytes, with signatures frozen as literals. Compute them once with a stdlib one-liner, not through the library, then assert that `sign_headers()` reproduces them.
- Negative cases per provider: one flipped body byte; re-serialised JSON (same dict, different bytes) fails; missing header; non-ASCII signature header gives `InvalidSignatureError`, not `TypeError`; `str` or `dict` body raises `TypeError`; second secret in the list verifies; Cashfree tolerance on and off with a fake clock, in seconds and milliseconds; PhonePe upper-case and prefixed header.

**Store contract (`tests/test_stores.py`)**
- One parametrised suite over memory, Redis (`fakeredis.FakeAsyncRedis`), Mongo-fake and Mongo-real. Each fixture yields `(store, advance_time)`: a fake clock for memory and Mongo, a real `asyncio.sleep` for Redis with a 50 ms lease and a 150 ms wait.
- Cases: claim then claim gives IN_PROGRESS; commit then claim gives DONE; release then claim gives ACQUIRED; wrong-token commit or release returns False and changes nothing; an expired lease is re-claimable and the stale owner's commit and release return False; an expired `done` record is re-claimable.
- Store race: `asyncio.gather` of 50 claims on one key with distinct tokens gives exactly one ACQUIRED and 49 IN_PROGRESS.

**Inbox race (`tests/test_inbox.py`)**
- 20 concurrent `inbox.process` calls on the same signed body, with a handler blocked on an `asyncio.Event`. Assert the handler ran once and the outcomes are one PROCESSED and 19 IN_PROGRESS. Set the event, then one more delivery gives DUPLICATE with the handler count still 1.
- Also: handler raises, so the claim is released and the next delivery runs the handler; store raises, so the error propagates.

**Mongo honesty**
- `tests/fake_mongo.py` is a roughly 50-line fake collection that interprets only the operators the store uses: equality, `$lte`, `$gt`, `$set`, `$unset`, and an upsert that raises `DuplicateKeyError`. It verifies the store's Python branching and exact filters, not MongoDB.
- The real-server run is the same contract suite, executed only when `PAYINBOX_TEST_MONGO_URL` is set and skipped otherwise.
- Unverified locally: real upsert-race atomicity, TTL index creation, `AsyncMongoClient` wire behaviour, BSON millisecond truncation. Redis is likewise verified only against fakeredis. The README states both.

**CLI (`tests/test_cli.py`)**
- `cli.run(args, client: httpx.AsyncClient) -> int` is the testable core; `main(argv)` parses arguments and calls `asyncio.run`.
- With `httpx.MockTransport`: the captured request verifies with the provider class; `duplicate` sends two byte-identical requests; the `tampered` request fails `verify()`.
- End to end, over `ASGITransport` against a FastAPI app using `Inbox` and `MemoryStore`:

| Variant | Expected responses | Handler runs | Exit code |
|---|---|---|---|
| `valid` | 200 | 1 | 0 |
| `duplicate` | 200, 200 | 1 | 0 |
| `tampered` | 400 | 0 | 0 |

- Exit code is 0 when the responses match the variant's expectation and 1 otherwise.
- For PhonePe, `tampered` sends a wrong credential hash, because a body tamper is undetectable. The CLI help says so.

**Zero-dependency guard (`tests/test_stdlib_only.py`)**
- A subprocess runs `import payinbox` (with `PYTHONPATH=src`) and asserts none of `fastapi`, `starlette`, `pydantic`, `httpx`, `redis`, `pymongo` is in `sys.modules`.

## Steps

Run everything from `D:\Project\payinbox`. Every step ends with both of these green:

- `.venv/Scripts/python -m pytest -q`
- `.venv/Scripts/python -m ruff check .`

Chunk dependencies: A first; then B and C in any order; D needs B and C; F needs B; G needs B and D.

### Chunk A: scaffold and core model

1. Project skeleton.
   - Files: `pyproject.toml`, `.gitignore`, `LICENSE` (MIT, copyright Karanjeet Singh), `src/payinbox/__init__.py`, `src/payinbox/py.typed`, `tests/test_stdlib_only.py`.
   - `pyproject.toml`: hatchling, src layout, version 0.1.0, `requires-python = ">=3.10"`, no runtime dependencies; extras `fastapi`, `redis`, `mongo = ["pymongo>=4.13"]`, `httpx`; `[project.scripts] payinbox = "payinbox.cli:main"`; pytest `pythonpath = ["src"]`, `asyncio_mode = "auto"`; ruff `target-version = "py310"`.
   - Verify: `pytest -q` passes. `.venv/Scripts/python -m hatchling build -t wheel` writes `dist/payinbox-0.1.0-py3-none-any.whl`.
2. Errors and the event model.
   - Files: `src/payinbox/errors.py`, `src/payinbox/events.py`, `tests/test_events.py`.
   - Cases: `rupees_to_paise("170.00") == 17000`, `Decimal("0.1")` gives 10, `float` raises `TypeError`, `"1.005"` raises `PayloadError`.
3. Tracker.
   - Files: `src/payinbox/tracker.py`, `tests/test_tracker.py`.
   - A full 6 by 5 parametrised table of (current including `None`, incoming, expected), plus the sequence `failed, authorized, captured` and an out-of-order shuffle converging to the same final status.

### Chunk B: providers (needs A)

4. Razorpay. Files: `src/payinbox/providers/__init__.py`, `providers/base.py`, `providers/razorpay.py`, `src/payinbox/samples.py`, `tests/vectors.py`, `tests/test_razorpay.py`. Tests include the RFC 4231 vector, the negatives, every row of the mapping table and the dedupe key ignoring `x-razorpay-event-id`.
5. Cashfree. Files: `providers/cashfree.py`, `tests/test_cashfree.py`; extend `samples.py` and `vectors.py`. Tests include the no-separator RFC vector, `170.00` giving `17000` with no float anywhere in `raw`, both idempotency header names, and tolerance off by default.
6. PhonePe. Files: `providers/phonepe.py`, `tests/test_phonepe.py`; extend `samples.py` and `vectors.py`. Tests include `body_authenticated is False`, a modified body still verifying (documented weakness, asserted on purpose), and wrong credentials rejected.

### Chunk C: stores (needs A only; independent of B)

7. Protocol, memory store and the contract suite. Files: `src/payinbox/stores/__init__.py`, `stores/base.py`, `stores/memory.py`, `tests/test_stores.py`.
8. Redis store. Files: `stores/redis.py`; add the fakeredis parameter. This exercises the Lua through lupa.
9. Mongo store. Files: `stores/mongo.py`, `tests/fake_mongo.py`; add the `mongo-fake` and `mongo-real` parameters. `pytest tests/test_stores.py -q -rs` shows `mongo-fake` passing and `mongo-real` SKIPPED with reason `PAYINBOX_TEST_MONGO_URL not set`.

### Chunk D: Inbox and FastAPI (needs B and C)

10. Inbox. Files: `src/payinbox/inbox.py`, `tests/test_inbox.py`. Includes the race test, release on handler error, release on `CancelledError`, commit returning False logging a warning, and a store exception propagating. Finish the `payinbox/__init__.py` re-exports here; `tests/test_stdlib_only.py` must still pass.
11. FastAPI helper. Files: `src/payinbox/fastapi.py`, `tests/test_fastapi.py` (`httpx.AsyncClient` with `ASGITransport`). Cases: 200 processed; 200 duplicate with handler count 1; 409 while a first request is parked in its handler; 400 on bad signature with handler count 0; 500 when the handler raises followed by a successful retry; 500 when the store raises; a route using `Depends` works. Run `pytest -W error::DeprecationWarning tests/test_fastapi.py`.

### Chunk F: reconcile (needs B)

12. Files: `src/payinbox/reconcile.py`, `tests/test_reconcile.py` (`httpx.MockTransport`). Per provider, assert the exact URL (production and sandbox, order id percent-quoted), the auth headers (Basic for Razorpay; `x-client-id`, `x-client-secret`, `x-api-version` for Cashfree; `O-Bearer` for PhonePe), every status value in the map, Cashfree rupees converted to paise, and a 404 raising `httpx.HTTPStatusError`.

### Chunk G: CLI and README (needs B and D)

13. CLI. Files: `src/payinbox/cli.py`, `src/payinbox/__main__.py`, `tests/test_cli.py`. Interface: `payinbox send {razorpay|cashfree|phonepe} --url URL --secret S [--event TYPE] [--variant valid|duplicate|tampered]`. PhonePe takes `--username` and `--password`. Sample ids are random per run. Built on argparse. With `PYTHONPATH=src`, `.venv/Scripts/python -m payinbox send --help` exits 0.
14. README. Contents: pitch; install extras; the quick start above; outcome-to-HTTP table; at-least-once and lease guidance; PhonePe warning (confirm through `phonepe_payments` before treating as paid); tracker with the Mongo recipe; reconcile example; CLI usage; a "what is and is not verified" section covering Mongo and Redis real servers and the brief's open questions. `ruff format --check .` is clean.

## Out of scope

PhonePe HMAC mode and legacy X-VERIFY; Django; other providers; a persistent status store; PyPI publishing; a docs site; synchronous handlers and stores; wrapping store or httpx exceptions; refund-amount accounting; PhonePe OAuth token fetching (the caller passes `access_token`); app-level exception handlers, middleware or route factories; background sweeping in `MemoryStore`; editable install.

## Risks

- Mongo and Redis atomicity is unproven against real servers (env-gated suite, README statement).
- A handler that outlives its lease runs twice (60 s default, warning on lost commit, documented at-least-once, tracker makes repeats harmless).
- Provider retries may not be byte- or field-identical; a duplicate then runs the handler again, which is the safe direction.
- Cashfree timestamp semantics are unverified; tolerance is off by default.
- PhonePe bodies are forgeable by anyone holding the static header (`body_authenticated=False`, README warning, a test asserts the weakness).
- The Redis expiry test uses real time and may be flaky on Windows (50 ms lease, 150 ms wait; widen if flaky).
