from fractions import Fraction
from typing import Callable, NamedTuple

import boa
import pytest

from tests.utils import max_approve
from tests.utils.constants import WAD
from tests.utils.deployers import SHRINK_ZAP_DEPLOYER

N_BANDS = 10
HOUR = 3600
RATE = WAD // (
    365 * 86400
)  # debt grows 100% a year, so health falls about 0.28pp a day


class Measure(NamedTuple):
    """A position as the zap sees it, in exact shares of the debt."""

    fresh: Fraction  # health right after the controller places a position
    loss: Fraction  # health lost against it
    budget: Fraction  # loss up to which the controller still accepts a shrink


@pytest.fixture(scope="module")
def shrink_zap():
    return SHRINK_ZAP_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def borrower():
    return boa.env.generate_address("borrower")


@pytest.fixture(scope="module")
def keeper():
    return boa.env.generate_address("keeper")


@pytest.fixture
def loan(controller, collateral_token, monetary_policy, admin, borrower, shrink_zap):
    """The borrower's loan at the highest debt, accruing interest, with the zap approved."""
    monetary_policy.set_rate(RATE, sender=admin)
    collateral = 1000 * 10 ** collateral_token.decimals()
    boa.deal(collateral_token, borrower, collateral)
    with boa.env.prank(borrower):
        max_approve(collateral_token, controller)
        controller.create_loan(
            collateral, controller.max_borrowable(collateral, N_BANDS), N_BANDS
        )
        controller.approve(shrink_zap, True)


@pytest.fixture
def convert_bands(
    amm, collateral_token, borrowed_token, borrower, loan
) -> Callable[[float], None]:
    """Soft-liquidate the borrower: a trader buys the collateral of the top `bands` bands."""

    def fn(bands: float):
        trader = boa.env.generate_address("trader")
        top = amm.read_user_tick_numbers(borrower)[0]
        whole = int(bands)
        amount_out = sum(amm.bands_y(top + i) for i in range(whole))
        amount_out += int(amm.bands_y(top + whole) * (bands - whole))
        amount_out //= 10 ** (18 - collateral_token.decimals())
        amount_in = amm.get_dx(0, 1, amount_out)
        boa.deal(borrowed_token, trader, amount_in)
        with boa.env.prank(trader):
            max_approve(borrowed_token, amm)
            amm.exchange_dy(0, 1, amount_out, amount_in)

    return fn


@pytest.fixture
def measure(controller, borrower) -> Callable[[], Measure]:
    def fn() -> Measure:
        _, borrowed, debt, _ = controller.user_state(borrower)
        discount = Fraction(
            controller.loan_discount() + controller.extra_health(borrower), WAD
        )
        fresh = (1 - Fraction(controller.liquidation_discount(), WAD)) / (
            1 - discount
        ) - 1
        return Measure(
            fresh=fresh,
            loss=fresh - Fraction(controller.health(borrower), WAD),
            budget=(1 + fresh) * discount * borrowed / debt,
        )

    return fn


@pytest.fixture
def lose_health(measure) -> Callable[[float], None]:
    """Let interest accrue until the loss reaches the given share of fresh health."""

    def fn(share_of_fresh: float):
        while measure().loss < share_of_fresh * measure().fresh:
            boa.env.time_travel(HOUR)

    return fn
