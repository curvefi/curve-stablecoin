from fractions import Fraction

import boa
import pytest

from tests.utils.constants import MAX_UINT256, WAD
from tests.zaps.shrink.conftest import DEFAULT_HEALTH_BANDS, answer


def rule(controller, amm, user, health_bands: int):
    """The zap's condition in exact fractions of what the market returns."""
    health = Fraction(controller.health(user, True), WAD)
    _, borrowed, debt, _ = controller.user_state(user)
    if borrowed < debt:
        after = answer(controller.repay_health_preview, 0, 0, user, True, False)
        if isinstance(after, str):
            return after
        if (1 + Fraction(after, WAD)) * (amm.A() - 1) < (1 + health) * amm.A():
            return False
    return health * amm.A() <= Fraction(health_bands, WAD)


def one_band_higher(health: int, A: int) -> int:
    """The least health whose cover of the debt, 1 + health, is a band above that of `health`."""
    return -((WAD + health) * A // -(A - 1)) - WAD


@pytest.mark.parametrize("step", [0.5, 3])
def test_follows_the_rule(shrink_zap, controller, amm, borrower, walk, step):
    """Down through all bands and back up, the zap agrees with the rule at the threshold
    of the position's own health and on both sides of it."""
    stops = [step * i for i in range(1, int(11 / step) + 1)]
    seen = set()
    for depth in stops + stops[-2::-1] + [-1]:
        walk(depth, step)
        edge = max(0, controller.health(borrower, True) * amm.A())
        for health_bands in {0, DEFAULT_HEALTH_BANDS, max(0, edge - 1), edge, edge + 1}:
            shrink_zap.set_params(health_bands, sender=borrower)
            expected = rule(controller, amm, borrower, health_bands)
            assert answer(shrink_zap.shrink_allowed, controller, borrower) == expected
            seen.add(expected)
    assert {False, True} < seen


@pytest.mark.parametrize("health", [-WAD, -1, 0, 1, WAD // 40, 10**58])
@pytest.mark.parametrize("A", [2, 75, 10000])
@pytest.mark.parametrize("health_bands", [0, DEFAULT_HEALTH_BANDS, MAX_UINT256])
def test_threshold(shrink_zap, stub_market, borrower, health, A, health_bands):
    stub_market.set_state(health, one_band_higher(health, A), 1, 2, A)
    shrink_zap.set_params(health_bands, sender=borrower)

    assert shrink_zap.shrink_allowed(stub_market, borrower) == (
        health * A <= health_bands
    )


@pytest.mark.parametrize("health", [-1, 0, WAD // 40])
def test_shrink_has_to_raise_cover_by_a_band(shrink_zap, stub_market, borrower, health):
    enough = one_band_higher(health, 100)
    for after in (health, enough - 1, enough):
        stub_market.set_state(health, after, 1, 2, 100)
        assert shrink_zap.shrink_allowed(stub_market, borrower) == (after == enough)


@pytest.mark.parametrize("health", [-1, 0, WAD // 40])
@pytest.mark.parametrize("borrowed", [2, 3])
def test_close_needs_no_raise(shrink_zap, stub_market, borrower, health, borrowed):
    stub_market.set_state(health, health - 1, borrowed, 2, 100)
    assert shrink_zap.shrink_allowed(stub_market, borrower)


def test_higher_liquidation_discount_counts_against(
    shrink_zap, controller, amm, configurator, admin, borrower, walk
):
    """The shrink stores the market's liquidation discount for the borrower, so after a raise
    of it a shrink that would lower the borrower's health is refused."""
    walk(3, 3)
    assert shrink_zap.shrink_allowed(controller, borrower)

    loan_discount = controller.loan_discount()
    configurator.set_borrowing_discounts(
        controller, loan_discount, loan_discount - WAD // 200, sender=admin
    )

    health = controller.health(borrower, True)
    assert health * amm.A() <= DEFAULT_HEALTH_BANDS
    assert controller.repay_health_preview(0, 0, borrower, True, False) <= health
    assert not shrink_zap.shrink_allowed(controller, borrower)


def test_not_converted(shrink_zap, controller, borrower, loan):
    with boa.reverts("No coins to repay"):
        shrink_zap.shrink_allowed(controller, borrower)


def test_no_loan(shrink_zap, controller, borrower):
    with boa.reverts("Loan doesn't exist"):
        shrink_zap.shrink_allowed(controller, borrower)
