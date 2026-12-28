import boa
import pytest

from tests.zaps.shrink.conftest import answer


def test_shrink(
    shrink_zap,
    controller,
    amm,
    borrowed_token,
    collateral_token,
    borrower,
    keeper,
    walk,
):
    walk(5.5, 3)
    collateral, borrowed, debt, n_bands = controller.user_state(borrower)
    health = controller.health(borrower, False)
    preview = controller.repay_health_preview(0, 0, borrower, True, False)
    wallets = [
        (t, a, t.balanceOf(a))
        for t in (borrowed_token, collateral_token)
        for a in (borrower, keeper)
    ]
    assert shrink_zap.shrink_allowed(controller, borrower)

    shrink_zap.shrink(controller, borrower, sender=keeper)

    state = controller.user_state(borrower)
    assert state[:3] == [collateral, 0, debt - borrowed] and state[3] < n_bands
    assert amm.read_user_tick_numbers(borrower)[0] > amm.active_band()
    # the preview is exact up to the units that the AMM rounds off in a deposit
    assert abs(controller.health(borrower, False) - preview) < 10**12
    assert preview > health
    for token, account, balance in wallets:
        assert token.balanceOf(account) == balance
    for token in (borrowed_token, collateral_token):
        assert token.balanceOf(shrink_zap) == 0


def test_close(
    shrink_zap,
    controller,
    borrowed_token,
    collateral_token,
    borrower,
    keeper,
    walk,
    accrue_interest,
):
    """When the converted part covers the debt, the loan is closed and the borrower gets the rest."""
    walk(10.5, 0.1)
    while not shrink_zap.shrink_allowed(controller, borrower):
        accrue_interest()
    collateral, borrowed, debt, _ = controller.user_state(borrower)
    assert borrowed >= debt and controller.health(borrower, True) > 0
    wallets = {
        t: (t.balanceOf(borrower), t.balanceOf(keeper))
        for t in (borrowed_token, collateral_token)
    }

    shrink_zap.shrink(controller, borrower, sender=keeper)

    assert not controller.loan_exists(borrower)
    for token, rest in (
        (borrowed_token, borrowed - debt),
        (collateral_token, collateral),
    ):
        assert token.balanceOf(borrower) == wallets[token][0] + rest
        assert token.balanceOf(keeper) == wallets[token][1]
        assert token.balanceOf(shrink_zap) == 0


@pytest.mark.parametrize("n_bands", [50], indirect=True)
def test_shrink_again(shrink_zap, controller, amm, borrower, keeper, walk, n_bands):
    """A wide position is cut step by step as the price keeps falling."""
    shrinks = 0
    for depth in range(3, n_bands + 15, 3):
        walk(depth, 3)
        if answer(shrink_zap.shrink_allowed, controller, borrower) is not True:
            continue
        debt = controller.user_state(borrower)[2]
        shrink_zap.shrink(controller, borrower, sender=keeper)
        shrinks += 1
        if not controller.loan_exists(borrower):
            break
        assert controller.user_state(borrower)[2] < debt
        assert amm.read_user_tick_numbers(borrower)[0] > amm.active_band()
    assert shrinks >= 2


@pytest.mark.parametrize("depth", [3, 10.5], ids=["partly converted", "converted"])
def test_not_allowed(shrink_zap, controller, borrower, keeper, walk, depth):
    """A position that lost nothing on its way down is left alone."""
    walk(depth, 0.1)
    with boa.reverts("Not allowed"):
        shrink_zap.shrink(controller, borrower, sender=keeper)


def test_not_approved(shrink_zap, controller, borrower, keeper, walk):
    walk(5.5, 3)
    controller.approve(shrink_zap, False, sender=borrower)

    assert shrink_zap.shrink_allowed(controller, borrower)
    with boa.reverts():
        shrink_zap.shrink(controller, borrower, sender=keeper)
