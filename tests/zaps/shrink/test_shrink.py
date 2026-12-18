import boa

from tests.utils.constants import WAD
from tests.zaps.shrink.conftest import N_BANDS


def test_shrink(
    shrink_zap,
    controller,
    amm,
    borrowed_token,
    collateral_token,
    borrower,
    keeper,
    convert_bands,
    lose_health,
    measure,
):
    convert_bands(3)
    lose_health(0.35)
    collateral, borrowed, debt, n_bands = controller.user_state(borrower)
    wallets = [
        (t, a, t.balanceOf(a))
        for t in (borrowed_token, collateral_token)
        for a in (borrower, keeper)
    ]
    assert shrink_zap.shrink_allowed(controller, borrower)

    shrink_zap.shrink(controller, borrower, sender=keeper)

    assert controller.user_state(borrower) == [
        collateral,
        0,
        debt - borrowed,
        n_bands - 3,
    ]
    assert amm.read_user_tick_numbers(borrower)[0] > amm.active_band()
    # health is back at the fresh level, plus at most the part of a band the placement rounds off
    assert 0 >= measure().loss * amm.A() > -1.1
    assert not shrink_zap.shrink_allowed(controller, borrower)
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
    convert_bands,
    lose_health,
):
    """When the converted part covers the debt, the loan is closed and the borrower gets the rest."""
    convert_bands(N_BANDS - 0.5)
    lose_health(0.8)
    collateral, borrowed, debt, _ = controller.user_state(borrower)
    assert borrowed >= debt and collateral > 0 and controller.health(borrower) > 0
    wallets = {
        t: (t.balanceOf(borrower), t.balanceOf(keeper))
        for t in (borrowed_token, collateral_token)
    }
    assert shrink_zap.shrink_allowed(controller, borrower)

    shrink_zap.shrink(controller, borrower, sender=keeper)

    assert not controller.loan_exists(borrower)
    for token, rest in (
        (borrowed_token, borrowed - debt),
        (collateral_token, collateral),
    ):
        assert token.balanceOf(borrower) == wallets[token][0] + rest
        assert token.balanceOf(keeper) == wallets[token][1]
        assert token.balanceOf(shrink_zap) == 0


def test_not_allowed(shrink_zap, controller, borrower, keeper, convert_bands):
    convert_bands(3)
    with boa.reverts("Not allowed"):
        shrink_zap.shrink(controller, borrower, sender=keeper)


def test_not_approved(
    shrink_zap, controller, borrower, keeper, convert_bands, lose_health
):
    convert_bands(3)
    lose_health(0.35)
    controller.approve(shrink_zap, False, sender=borrower)

    assert shrink_zap.shrink_allowed(controller, borrower)
    with boa.reverts():
        shrink_zap.shrink(controller, borrower, sender=keeper)


def test_loss_over_budget(
    shrink_zap, controller, amm, borrower, keeper, convert_bands, lose_health, measure
):
    """Past the budget the conditions can still hold, but the controller has no room for the rest."""
    convert_bands(0.5)
    lose_health(0.8)
    m = measure()
    assert m.loss - m.budget > 1 / amm.A()  # further than band rounding can make up for
    shrink_zap.set_params(0, 0, WAD, sender=borrower)

    assert shrink_zap.shrink_allowed(controller, borrower)
    with boa.reverts("Debt too high"):
        shrink_zap.shrink(controller, borrower, sender=keeper)
