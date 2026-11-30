"""Forward-only payment status tracking.

Webhooks arrive late, twice and out of order. Ranking the statuses and only
ever moving up makes every arrival order end in the same status.
"""

from __future__ import annotations

from collections.abc import Mapping

from payinbox.events import PaymentStatus

# FAILED ranks below AUTHORIZED because Razorpay can authorise a payment up to
# three days after reporting it failed (late authorisation).
RANK: Mapping[PaymentStatus, int] = {
    PaymentStatus.PENDING: 0,
    PaymentStatus.FAILED: 1,
    PaymentStatus.AUTHORIZED: 2,
    PaymentStatus.CAPTURED: 3,
    PaymentStatus.REFUNDED: 4,
}


def advance(current: PaymentStatus | None, incoming: PaymentStatus) -> PaymentStatus:
    """Return the status a payment should have after seeing `incoming`.

    The result is `incoming` only when it ranks above `current`; otherwise
    `current` is returned unchanged, so `new is not current` detects a change.
    """
    if current is None or RANK[incoming] > RANK[current]:
        return incoming
    return current
