"""In-memory dedupe store for one process: development and tests only."""

from __future__ import annotations

import time
from collections.abc import Callable

from payinbox.stores.base import ClaimState

_PROCESSING = "processing"
_DONE = "done"


class MemoryStore:
    """A dict-backed `DedupeStore`.

    State is lost on restart and is not shared between processes, so this is
    not for production. Expired entries are dropped when their key is next
    used; there is no background sweep.
    """

    # There is deliberately no lock. No method contains an `await`, so each
    # runs to completion without yielding to the event loop and is atomic with
    # respect to every other coroutine on that loop.

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, tuple[str, str, float]] = {}

    def _live(self, key: str) -> tuple[str, str, float] | None:
        entry = self._entries.get(key)
        if entry is not None and entry[2] <= self._clock():
            del self._entries[key]
            return None
        return entry

    def _holds(self, key: str, token: str) -> bool:
        entry = self._live(key)
        return entry is not None and entry[:2] == (_PROCESSING, token)

    async def claim(self, key: str, token: str, *, lease_seconds: float) -> ClaimState:
        """Try to take the key for `lease_seconds`."""
        entry = self._live(key)
        if entry is None:
            self._entries[key] = (_PROCESSING, token, self._clock() + lease_seconds)
            return ClaimState.ACQUIRED
        return ClaimState.DONE if entry[0] == _DONE else ClaimState.IN_PROGRESS

    async def commit(self, key: str, token: str, *, retention_seconds: float) -> bool:
        """Mark the key done for `retention_seconds`. False if the claim was lost."""
        if not self._holds(key, token):
            return False
        self._entries[key] = (_DONE, token, self._clock() + retention_seconds)
        return True

    async def release(self, key: str, token: str) -> bool:
        """Give the key up so it can be claimed again. False if the claim was lost."""
        if not self._holds(key, token):
            return False
        del self._entries[key]
        return True
