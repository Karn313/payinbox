"""The forward-only status tracker."""

from itertools import permutations

import pytest

from payinbox import PaymentStatus, advance
from payinbox.tracker import RANK

PENDING = PaymentStatus.PENDING
FAILED = PaymentStatus.FAILED
AUTHORIZED = PaymentStatus.AUTHORIZED
CAPTURED = PaymentStatus.CAPTURED
REFUNDED = PaymentStatus.REFUNDED

INCOMING = [PENDING, FAILED, AUTHORIZED, CAPTURED, REFUNDED]

# One row per current status; the columns are the incoming statuses in the
# order of INCOMING. Written out by hand so the test does not restate RANK.
EXPECTED = {
    None: [PENDING, FAILED, AUTHORIZED, CAPTURED, REFUNDED],
    PENDING: [PENDING, FAILED, AUTHORIZED, CAPTURED, REFUNDED],
    FAILED: [FAILED, FAILED, AUTHORIZED, CAPTURED, REFUNDED],
    AUTHORIZED: [AUTHORIZED, AUTHORIZED, AUTHORIZED, CAPTURED, REFUNDED],
    CAPTURED: [CAPTURED, CAPTURED, CAPTURED, CAPTURED, REFUNDED],
    REFUNDED: [REFUNDED, REFUNDED, REFUNDED, REFUNDED, REFUNDED],
}

TABLE = [
    (current, incoming, expected)
    for current, row in EXPECTED.items()
    for incoming, expected in zip(INCOMING, row)
]


@pytest.mark.parametrize(("current", "incoming", "expected"), TABLE)
def test_advance(current, incoming, expected):
    assert advance(current, incoming) is expected


def test_table_covers_every_pair():
    assert len(TABLE) == 6 * 5


def test_rank_orders_every_status():
    assert sorted(RANK, key=RANK.__getitem__) == INCOMING


def test_late_authorisation_sequence():
    status = None
    seen = []
    for incoming in [FAILED, AUTHORIZED, CAPTURED]:
        status = advance(status, incoming)
        seen.append(status)
    assert seen == [FAILED, AUTHORIZED, CAPTURED]


@pytest.mark.parametrize("order", list(permutations([FAILED, AUTHORIZED, CAPTURED])))
def test_any_arrival_order_converges(order):
    status = None
    for incoming in order:
        status = advance(status, incoming)
    assert status is CAPTURED
