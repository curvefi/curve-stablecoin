import math
from typing import Callable

import boa
import pytest

from tests.utils import max_approve
from tests.utils.constants import WAD
from tests.utils.deployers import SHRINK_ZAP_DEPLOYER, SHRINK_ZAP_MARKET_DEPLOYER

HOUR = 3600
RATE = WAD // (365 * 86400)  # debt grows 100% a year
DEFAULT_HEALTH_BANDS = 25 * WAD // 10

REFUSALS = ("No coins to repay", "Can't shrink", "Debt too high")


def answer(call, *args):
    """The answer of a view, or the controller's reason for refusing a shrink."""
    try:
        return call(*args)
    except boa.BoaError as error:
        reason = error.stack_trace.last_frame.pretty_vm_reason
        if reason not in REFUSALS:
            raise
        return reason


@pytest.fixture(scope="module")
def shrink_zap():
    return SHRINK_ZAP_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def stub_market():
    return SHRINK_ZAP_MARKET_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def borrower():
    return boa.env.generate_address("borrower")


@pytest.fixture(scope="module")
def keeper():
    return boa.env.generate_address("keeper")


@pytest.fixture
def n_bands(request) -> int:
    return getattr(request, "param", 10)


@pytest.fixture
def loan(controller, collateral_token, borrower, shrink_zap, n_bands):
    """The borrower's loan at the highest debt, with the zap approved."""
    collateral = 1000 * 10 ** collateral_token.decimals()
    boa.deal(collateral_token, borrower, collateral)
    with boa.env.prank(borrower):
        max_approve(collateral_token, controller)
        controller.create_loan(
            collateral, controller.max_borrowable(collateral, n_bands), n_bands
        )
        controller.approve(shrink_zap, True)


@pytest.fixture
def walk(
    amm, price_oracle, admin, borrowed_token, collateral_token, loan
) -> Callable[[float, float], None]:
    """Move the oracle to `depth` bands below its first price in steps of `step` bands,
    with an arbitrage trade after each step. Larger steps cost the position more health."""
    trader = boa.env.generate_address("arbitrageur")
    for token in (borrowed_token, collateral_token):
        max_approve(token, amm, sender=trader)
    p0 = price_oracle.price()
    band = (amm.A() - 1) / amm.A()

    def fn(depth: float, step: float):
        start = math.log(price_oracle.price() / p0) / math.log(band)
        count = max(1, round(abs(depth - start) / step))
        for i in range(1, count + 1):
            price_oracle.set_price(
                int(p0 * band ** (start + (depth - start) * i / count)), sender=admin
            )
            boa.env.time_travel(600)
            amount, pump = amm.get_amount_for_price(amm.price_oracle())
            if amount:
                boa.deal(borrowed_token if pump else collateral_token, trader, amount)
                amm.exchange(int(not pump), int(pump), amount, 0, sender=trader)

    return fn


@pytest.fixture
def accrue_interest(monetary_policy, controller, admin) -> Callable[[], None]:
    """Let the debt grow for 6 hours at 100% a year."""
    monetary_policy.set_rate(RATE, sender=admin)
    controller.save_rate(sender=admin)

    def fn():
        boa.env.time_travel(6 * HOUR)

    return fn
