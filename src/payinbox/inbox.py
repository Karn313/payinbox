"""The inbox: verify a webhook, claim it, run the handler once, then commit."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from enum import Enum

from payinbox.events import Event
from payinbox.providers.base import Provider
from payinbox.stores.base import ClaimState, DedupeStore

logger = logging.getLogger(__name__)

Handler = Callable[[Event], Awaitable[None]]


class Outcome(str, Enum):
    """What `Inbox.process` did with a verified webhook."""

    PROCESSED = "processed"  # the handler ran and the event is recorded as done
    DUPLICATE = "duplicate"  # already done; the handler was not run
    IN_PROGRESS = "in_progress"  # another delivery is being handled right now


class Inbox:
    """Runs a handler at least once per event, and once in the normal case.

    A handler that outlives `lease_seconds` loses its claim, so a retry may
    run it again: handlers must be safe to repeat.
    """

    def __init__(
        self,
        provider: Provider,
        store: DedupeStore,
        *,
        lease_seconds: float = 60,
        retention_seconds: float = 259200,
    ) -> None:
        self.provider = provider
        self.store = store
        self.lease_seconds = lease_seconds
        self.retention_seconds = retention_seconds

    async def process(
        self, body: bytes, headers: Mapping[str, str], handler: Handler
    ) -> Outcome:
        """Verify the raw request and run `handler` unless it is a duplicate.

        Raises `VerificationError` or `PayloadError` for a bad request. An
        exception from the handler or the store propagates.
        """
        event = self.provider.construct_event(body, headers)
        token = secrets.token_hex(16)
        state = await self.store.claim(
            event.dedupe_key, token, lease_seconds=self.lease_seconds
        )
        if state is ClaimState.DONE:
            return Outcome.DUPLICATE
        if state is ClaimState.IN_PROGRESS:
            return Outcome.IN_PROGRESS
        try:
            await handler(event)
        # BaseException so that a cancelled request (client disconnect) also
        # gives the claim back; otherwise retries get 409 until the lease ends.
        except BaseException:
            # Shielded: an anyio cancel scope (Starlette's BaseHTTPMiddleware)
            # cancels again at every await, which would stop the release at
            # the store's first network call. Shielded, the release finishes
            # in the background while the cancellation propagates.
            await asyncio.shield(self.store.release(event.dedupe_key, token))
            raise
        if not await self.store.commit(
            event.dedupe_key, token, retention_seconds=self.retention_seconds
        ):
            logger.warning(
                "lease lost before commit; event may be processed again: %s",
                event.dedupe_key,
            )
        return Outcome.PROCESSED
