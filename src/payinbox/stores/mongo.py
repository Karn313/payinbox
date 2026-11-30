"""MongoDB dedupe store: one document per event, claimed with an atomic upsert."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from payinbox.stores.base import ClaimState

_PROCESSING = "processing"
_DONE = "done"


class MongoStore:
    """A `DedupeStore` on a MongoDB collection.

    Documents are `{_id: key, state, token, expires_at}`. Expiry is judged by
    the application clock, so app servers need roughly synchronised clocks.
    """

    def __init__(
        self,
        collection: AsyncCollection,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._collection = collection
        self._clock = clock

    async def ensure_indexes(self) -> None:
        """Create the TTL index that removes expired documents.

        This is cleanup only. Every query compares `expires_at` itself, so
        correctness never depends on when the TTL monitor runs.
        """
        await self._collection.create_index("expires_at", expireAfterSeconds=0)

    async def claim(self, key: str, token: str, *, lease_seconds: float) -> ClaimState:
        """Try to take the key for `lease_seconds`."""
        now = self._clock()
        try:
            # Either this matches an expired document and takes it over, or it
            # matches nothing and inserts. A live document makes the insert
            # collide on the unique _id index.
            await self._collection.update_one(
                {"_id": key, "expires_at": {"$lte": now}},
                {
                    "$set": {
                        "state": _PROCESSING,
                        "token": token,
                        "expires_at": now + timedelta(seconds=lease_seconds),
                    }
                },
                upsert=True,
            )
        except DuplicateKeyError:
            document = await self._collection.find_one({"_id": key})
            # A document that vanished in between also reads as in progress:
            # the provider retries, which is the safe direction.
            if document is not None and document["state"] == _DONE:
                return ClaimState.DONE
            return ClaimState.IN_PROGRESS
        return ClaimState.ACQUIRED

    async def commit(self, key: str, token: str, *, retention_seconds: float) -> bool:
        """Mark the key done for `retention_seconds`. False if the claim was lost."""
        now = self._clock()
        result = await self._collection.update_one(
            _held(key, token, now),
            {
                "$set": {
                    "state": _DONE,
                    "expires_at": now + timedelta(seconds=retention_seconds),
                },
                "$unset": {"token": ""},
            },
        )
        return result.matched_count == 1

    async def release(self, key: str, token: str) -> bool:
        """Give the key up so it can be claimed again. False if the claim was lost."""
        result = await self._collection.delete_one(_held(key, token, self._clock()))
        return result.deleted_count == 1


def _held(key: str, token: str, now: datetime) -> dict:
    """Filter matching the document only while `token` holds an unexpired claim."""
    return {
        "_id": key,
        "token": token,
        "state": _PROCESSING,
        "expires_at": {"$gt": now},
    }
