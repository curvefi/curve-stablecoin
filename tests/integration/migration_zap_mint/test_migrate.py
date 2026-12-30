import boa
import pytest

from tests.utils.deployers import ERC20_MOCK_DEPLOYER

DEBT = 100 * 10**18


def test_refinance(
    zap, borrower, source, destination, token, stablecoin, mint_factory, admin
):
    mint_factory.set_debt_ceiling(source, 0, sender=admin)
    balances = [t.balanceOf(borrower) for t in (token, stablecoin)]
    zap.migrate(0, 1, 12, DEBT, 0, sender=borrower)
    assert source.debt(borrower) == 0
    assert destination.user_state(borrower) == [10**18, 0, DEBT, 12]
    assert [t.balanceOf(borrower) for t in (token, stablecoin)] == balances
    assert token.balanceOf(zap) == stablecoin.balanceOf(zap) == 0
    assert token.allowance(zap, destination) == stablecoin.allowance(zap, source) == 0


@pytest.mark.parametrize("bands", [4, 50])
def test_health_boundary(zap, borrower, destination, bands):
    with boa.env.anchor():
        zap.migrate(0, 1, bands, DEBT, 0, sender=borrower)
        health = destination.health(borrower, True)

    with boa.reverts("Low health"):
        zap.migrate(0, 1, bands, DEBT, health + 1, sender=borrower)
    zap.migrate(0, 1, bands, DEBT, health, sender=borrower)
    assert destination.health(borrower, True) == health


def test_min_health_bounds_oracle_price(
    zap, borrower, destination, price_oracle, admin
):
    with boa.env.anchor():
        zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)
        health = destination.health(borrower, True)

    price_oracle.set_price(price_oracle.price() * 9 // 10, sender=admin)
    with boa.reverts("Low health"):
        zap.migrate(0, 1, 10, DEBT, health, sender=borrower)


@pytest.mark.parametrize(
    "failure", ["health", "debt", "token", "controller", "existing"]
)
def test_atomic_revert(failure, zap, borrower, source, destination, token, stablecoin):
    if failure == "token":
        token.approve(zap, 0, sender=borrower)
    if failure == "controller":
        destination.approve(zap, False, sender=borrower)
    if failure == "existing":
        token.approve(destination, 10**18, sender=borrower)
        destination.create_loan(10**18, DEBT, 10, sender=borrower)
    max_debt = DEBT - 1 if failure == "debt" else DEBT
    min_health = 10**30 if failure == "health" else 0
    before = (
        source.user_state(borrower),
        destination.debt(borrower),
        token.balanceOf(borrower),
    )
    with boa.reverts():
        zap.migrate(0, 1, 10, max_debt, min_health, sender=borrower)
    assert before == (
        source.user_state(borrower),
        destination.debt(borrower),
        token.balanceOf(borrower),
    )
    assert token.balanceOf(zap) == stablecoin.balanceOf(zap) == 0


def test_wrong_markets(zap, borrower, add_market):
    add_market(ERC20_MOCK_DEPLOYER.deploy(18))
    with boa.reverts("Wrong collateral"):
        zap.migrate(0, 2, 10, DEBT, 0, sender=borrower)
    with boa.reverts("Wrong direction"):
        zap.migrate(1, 0, 10, DEBT, 0, sender=borrower)


def test_unsolicited_callback(zap, borrower, destination):
    with boa.reverts("Unexpected callback"):
        zap.callback_deposit(borrower, 0, 0, DEBT, b"", sender=destination.address)


def test_in_liquidation(zap, source, destination, stablecoin, token):
    borrower = boa.env.generate_address("borrower")
    amount = 10**18
    debt = source.max_borrowable(amount, 10)
    amm = boa.load_vyi("curve_stablecoin/interfaces/IAMM.vyi").at(source.amm())
    with boa.env.prank(borrower):
        boa.deal(token, borrower, amount)
        token.approve(source, amount)
        source.create_loan(amount, debt, 10)
        stablecoin.approve(amm.address, debt)
        amm.exchange(0, 1, debt // 2, 0, borrower)
        assert source.user_state(borrower)[1] > 0
        with boa.reverts("In liquidation"):
            zap.migrate(0, 1, 10, debt, 0)


def test_accrued_interest(
    zap, borrower, source, destination, mint_monetary_policy, admin
):
    mint_monetary_policy.set_rate(10**9, sender=admin)
    source.save_rate()
    boa.env.time_travel(86400)
    accrued = source.debt(borrower)
    assert accrued > DEBT
    with boa.reverts("Invalid debt"):
        zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)
    zap.migrate(0, 1, 10, accrued, 0, sender=borrower)
    assert destination.debt(borrower) == accrued
    assert source.debt(borrower) == 0
