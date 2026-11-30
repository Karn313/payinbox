"""Redis dedupe store: one key per event, with the lease as the key's TTL."""

from __future__ import annotations

from redis.asyncio import Redis

from payinbox.stores.base import ClaimState

# The value is "p:<token>" while processing and "d" when done. Each script
# touches one key (cluster-safe) and returns an integer, so the client's
# decode_responses setting does not matter.

_CLAIM = """
if redis.call('SET', KEYS[1], 'p:' .. ARGV[1], 'NX', 'PX', ARGV[2]) then return 1 end
if redis.call('GET', KEYS[1]) == 'd' then return 2 end
return 0
"""

_COMMIT = """
if redis.call('GET', KEYS[1]) == 'p:' .. ARGV[1] then
  redis.call('SET', KEYS[1], 'd', 'PX', ARGV[2]); return 1 end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == 'p:' .. ARGV[1] then
  return redis.call('DEL', KEYS[1]) end
return 0
"""

_CLAIM_STATES = {
    1: ClaimState.ACQUIRED,
    2: ClaimState.DONE,
    0: ClaimState.IN_PROGRESS,
}


def _milliseconds(seconds: float) -> int:
    # Redis rejects a PX of zero.
    return max(1, int(seconds * 1000))


class RedisStore:
    """A `DedupeStore` on Redis. Expiry is the key's own TTL, kept by the server."""

    def __init__(self, client: Redis, *, prefix: str = "payinbox:") -> None:
        self._prefix = prefix
        self._claim = client.register_script(_CLAIM)
        self._commit = client.register_script(_COMMIT)
        self._release = client.register_script(_RELEASE)

    async def claim(self, key: str, token: str, *, lease_seconds: float) -> ClaimState:
        """Try to take the key for `lease_seconds`."""
        result = await self._claim(
            keys=[self._prefix + key], args=[token, _milliseconds(lease_seconds)]
        )
        return _CLAIM_STATES[result]

    async def commit(self, key: str, token: str, *, retention_seconds: float) -> bool:
        """Mark the key done for `retention_seconds`. False if the claim was lost."""
        result = await self._commit(
            keys=[self._prefix + key], args=[token, _milliseconds(retention_seconds)]
        )
        return result == 1

    async def release(self, key: str, token: str) -> bool:
        """Give the key up so it can be claimed again. False if the claim was lost."""
        result = await self._release(keys=[self._prefix + key], args=[token])
        return result == 1
