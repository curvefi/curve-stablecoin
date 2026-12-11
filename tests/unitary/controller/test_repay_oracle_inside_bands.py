import boa
import pytest

from tests.fuzz.strategies import REDEPOSIT_DEBT_MARGIN, max_redeposit_debt
from tests.utils import max_approve

N_BANDS = 6


@pytest.fixture(scope="module")
def collateral_amount(collateral_token):
    return int(N_BANDS * 0.05 * 10 ** collateral_token.decimals())


@pytest.mark.parametrize("bands_inside", [0, 1, 3])
def test_partial_repay_with_oracle_inside_bands(
    controller,
    amm,
    price_oracle,
    admin,
    borrowed_token,
    collateral_token,
    collateral_amount,
    bands_inside,
):
    """
    A max-LTV loan whose bands the oracle has fallen into (no trade, so the loan is
    not underwater) can only be partially repaid down to max_redeposit_debt: the
    redeposit must start below the oracle.
    """
    borrower = boa.env.eoa
    boa.deal(collateral_token, borrower, collateral_amount)
    max_approve(collateral_token, controller)
    max_approve(borrowed_token, controller)
    debt = controller.max_borrowable(collateral_amount, N_BANDS)
    controller.create_loan(collateral_amount, debt, N_BANDS)

    # Put the oracle in the middle of band n1 + bands_inside
    n1, _n2 = amm.read_user_tick_numbers(borrower)
    n = n1 + bands_inside
    price = (amm.p_oracle_up(n) + amm.p_oracle_up(n + 1)) // 2
    price_oracle.set_price(price, sender=admin)
    assert amm.price_oracle() == price
    assert amm.active_band_with_skip() < n1  # not underwater

    debt = controller.debt(borrower)
    boa.deal(borrowed_token, borrower, debt)

    # The original failure: a small partial repay reverts, preview included
    with boa.reverts("Debt too high"):
        controller.repay_health_preview(0, 1, borrower, False, False)
    with boa.reverts("Debt too high"):
        controller.repay(1)

    max_debt = max_redeposit_debt(controller, amm, borrower)
    assert 0 < max_debt < debt
    min_repay = debt - max_debt

    # The bound is within the closed form's safety margin of the real one
    with boa.reverts("Debt too high"):
        controller.repay(min_repay - 2 * (max_debt // REDEPOSIT_DEBT_MARGIN + 1))

    # The bound itself goes through, one band below the oracle's band
    controller.repay_health_preview(0, min_repay, borrower, False, False)
    controller.repay(min_repay)
    assert controller.debt(borrower) == max_debt
    new_n1, _ = amm.read_user_tick_numbers(borrower)
    assert new_n1 == n + 1
