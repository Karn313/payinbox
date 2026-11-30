"""The two-phase claim protocol every dedupe store implements."""

from __future__ import annotations

from enum import Enum
from typing import Protocol


class ClaimState(str, Enum):
    """Result of trying to claim a dedupe key."""

    ACQUIRED = "acquired"  # the caller now owns the key and should run the handler
    IN_PROGRESS = "in_progress"  # another caller holds an unexpired claim
    DONE = "done"  # the event was already processed


class DedupeStore(Protocol):
    """Claim a key, then commit it when the handler succeeds or release it.

    The token identifies the claimer. `commit` and `release` succeed only
    while the caller still holds an unexpired claim made with that token, so
    a worker whose lease ran out cannot touch a newer claim. An expired
    record, processing or done, can be claimed again.
    """

    async def claim(self, key: str, token: str, *, lease_seconds: float) -> ClaimState:
        """Try to take the key for `lease_seconds`."""
        ...

    async def commit(self, key: str, token: str, *, retention_seconds: float) -> bool:
        """Mark the key done for `retention_seconds`. False if the claim was lost."""
        ...

    async def release(self, key: str, token: str) -> bool:
        """Give the key up so it can be claimed again. False if the claim was lost."""
        ...
