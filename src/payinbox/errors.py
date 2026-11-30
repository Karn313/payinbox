"""Exceptions raised while verifying and parsing a webhook."""


class PayinboxError(Exception):
    """Base class for every error payinbox raises."""

    http_status = 400


class VerificationError(PayinboxError):
    """The request could not be proven to come from the provider."""


class MissingSignatureError(VerificationError):
    """A header required for verification is absent."""


class InvalidSignatureError(VerificationError):
    """No configured secret matches the signature."""


class TimestampError(VerificationError):
    """The signed timestamp is outside the allowed tolerance (Cashfree only)."""


class PayloadError(PayinboxError):
    """The signature is valid but the body is not usable.

    Raised when the body is not a JSON object or a known event lacks a
    required field.
    """
