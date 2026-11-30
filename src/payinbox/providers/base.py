"""What every provider shares: the verify-then-parse flow and small helpers."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, ClassVar

from payinbox.errors import PayloadError
from payinbox.events import Event, EventKind


class Provider(ABC):
    """Verifies one gateway's webhooks and turns them into an `Event`."""

    name: ClassVar[str]
    body_authenticated: ClassVar[bool] = True

    def verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        """Raise `VerificationError` unless the request is from the provider.

        `body` must be the raw request bytes: a signature covers bytes, so a
        decoded string or a parsed dict cannot be verified.
        """
        self._verify(_raw_bytes(body), lowercase(headers))

    def construct_event(self, body: bytes, headers: Mapping[str, str]) -> Event:
        """Verify the request, then parse the same bytes into an `Event`."""
        body = _raw_bytes(body)
        headers = lowercase(headers)
        self._verify(body, headers)
        try:
            return self._parse(body, headers)
        except (KeyError, TypeError, AttributeError) as exc:
            # The parsers index required fields directly; a verified body of
            # the wrong shape is a bad payload, not a crash.
            raise PayloadError(f"{self.name}: malformed payload: {exc!r}") from exc

    @abstractmethod
    def _verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        """Check the signature. `headers` has lowercase names."""

    @abstractmethod
    def _parse(self, body: bytes, headers: Mapping[str, str]) -> Event:
        """Build the event. Private: never call this on unverified bytes."""

    def _event(
        self,
        kind: EventKind,
        event_type: str,
        raw: Mapping[str, Any],
        key_parts: Sequence[object],
        **fields: Any,
    ) -> Event:
        """Build an `Event`; fields not given are `None`."""
        key = f"{self.name}:{'|'.join(str(part) for part in key_parts)}"
        return Event(
            provider=self.name,
            kind=kind,
            event_type=event_type,
            dedupe_key=hashlib.sha256(key.encode()).hexdigest(),
            body_authenticated=self.body_authenticated,
            raw=raw,
            **fields,
        )

    def _unknown_event(
        self, event_type: str, raw: Mapping[str, Any], body: bytes, **fields: Any
    ) -> Event:
        """An event type we do not model: de-duplicated on the whole body."""
        key_parts = (event_type, hashlib.sha256(body).hexdigest())
        return self._event(EventKind.UNKNOWN, event_type, raw, key_parts, **fields)


def _raw_bytes(body: bytes) -> bytes:
    if not isinstance(body, (bytes, bytearray)):
        raise TypeError(f"body must be raw bytes, not {type(body).__name__}")
    return bytes(body)


def lowercase(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy `headers` with lowercase names, for case-insensitive lookup."""
    return {name.lower(): value for name, value in headers.items()}


def secret_list(secrets: str | Sequence[str]) -> list[str]:
    """Normalise one secret or several to a non-empty list of non-empty secrets."""
    secrets = [secrets] if isinstance(secrets, str) else list(secrets)
    if not secrets:
        raise ValueError("at least one secret is required")
    # Anyone can sign with an empty key, e.g. from os.environ.get("SECRET", "").
    if not all(secrets):
        raise ValueError("a secret must not be empty")
    return secrets


def load_json(body: bytes) -> dict[str, Any]:
    """Parse a JSON object, reading decimals as `Decimal` so money stays exact."""
    try:
        data = json.loads(body, parse_float=Decimal)
    # RecursionError: a body nested too deeply for the parser.
    except (ValueError, RecursionError) as exc:
        raise PayloadError(f"body is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise PayloadError("body is not a JSON object")
    return data


def event_name(data: Mapping[str, Any], field: str) -> str:
    """Return the event type stored in `field`, which must be a string."""
    name = data.get(field)
    if not isinstance(name, str):
        raise PayloadError(f"missing {field!r}")
    return name


def required_id(entity: Mapping[str, Any], field: str) -> Any:
    """Return the id in `field`, which goes into the dedupe key and must be set."""
    value = entity[field]
    if value is None:
        raise PayloadError(f"{field!r} is null")
    return value


def integer_paise(value: Any) -> int | None:
    """Return an amount the provider sends in paise: an `int`, or `None` if absent."""
    # bool is an int subclass, so it has to be excluded by name.
    if value is None or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    raise PayloadError(f"amount is not integer paise: {value!r}")


def from_epoch(value: Any, *, milliseconds: bool = False) -> datetime | None:
    """Convert a unix timestamp to a UTC datetime, or `None` if it is not one."""
    try:
        seconds = value / 1000 if milliseconds else value
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
