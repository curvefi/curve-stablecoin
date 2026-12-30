import boa
import pytest

from tests.integration.migration_zap_lend.conftest import DEBT, SEED
from tests.utils import filter_logs
from tests.utils.deployers import ERC20_MOCK_DEPLOYER, MIGRATION_ZAP_LEND_DEPLOYER


def test_refinance(zap, borrower, source, destination, token, asset):
    old, new = source["controller"], destination["controller"]
    balances = [t.balanceOf(borrower) for t in (token, asset)]
    liquidity = [m["controller"].available_balance() for m in (source, destination)]
    zap.migrate(0, 1, 12, DEBT, 0, sender=borrower)
    (event,) = filter_logs(zap, "Migrate")
    assert (event.user, event.source, event.destination) == (
        borrower,
        old.address,
        new.address,
    )
    assert (event.collateral, event.debt) == (10**18, DEBT)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower) == [10**18, 0, DEBT, 12]
    assert [t.balanceOf(borrower) for t in (token, asset)] == balances
    assert [m["controller"].available_balance() for m in (source, destination)] == [
        liquidity[0] + DEBT,
        liquidity[1] - DEBT,
    ]
    assert token.balanceOf(zap) == asset.balanceOf(zap) == 0
    assert token.allowance(zap, new) == asset.allowance(zap, old) == 0


@pytest.mark.parametrize("bands", [4, 50])
def test_health_boundary(zap, borrower, source, destination, token, bands):
    old, new = source["controller"], destination["controller"]
    with boa.env.anchor():
        zap.migrate(0, 1, bands, DEBT, 0, sender=borrower)
        health = new.health(borrower, True)

    before = old.user_state(borrower)
    with boa.reverts("Low health"):
        zap.migrate(0, 1, bands, DEBT, health + 1, sender=borrower)
    assert old.user_state(borrower) == before
    assert not new.loan_exists(borrower)
    assert token.allowance(borrower, zap) == 10**18

    zap.migrate(0, 1, bands, DEBT, health, sender=borrower)
    assert new.health(borrower, True) == health
    assert new.user_state(borrower)[3] == bands


def test_min_health_bounds_oracle_price(
    zap, borrower, destination, price_oracle, admin
):
    new = destination["controller"]
    with boa.env.anchor():
        zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)
        health = new.health(borrower, True)

    price_oracle.set_price(price_oracle.price() * 9 // 10, sender=admin)
    with boa.reverts("Low health"):
        zap.migrate(0, 1, 10, DEBT, health, sender=borrower)


@pytest.mark.parametrize(
    "failure", ["debt", "token", "controller", "existing", "liquidity", "cap"]
)
def test_atomic_revert(
    failure, zap, borrower, source, destination, token, asset, configurator, admin
):
    old, new = source["controller"], destination["controller"]
    if failure == "token":
        token.approve(zap, 0, sender=borrower)
    if failure == "controller":
        new.approve(zap, False, sender=borrower)
    if failure == "existing":
        token.approve(new, 10**18, sender=borrower)
        new.create_loan(10**18, DEBT, 10, sender=borrower)
    if failure == "liquidity":
        # Lenders left the V2 vault with less than the debt.
        destination["vault"].withdraw(SEED - DEBT + 1, sender=admin)
    if failure == "cap":
        configurator.set_borrow_cap(new, DEBT - 1, sender=admin)
    max_debt = DEBT - 1 if failure == "debt" else DEBT
    before = (
        old.user_state(borrower),
        new.debt(borrower),
        token.balanceOf(borrower),
    )
    with boa.reverts():
        zap.migrate(0, 1, 10, max_debt, 0, sender=borrower)
    assert before == (
        old.user_state(borrower),
        new.debt(borrower),
        token.balanceOf(borrower),
    )
    assert token.balanceOf(zap) == asset.balanceOf(zap) == 0


def test_wrong_markets(zap, borrower, add_market, token, asset):
    add_market(ERC20_MOCK_DEPLOYER.deploy(18), asset)
    with boa.reverts("Wrong collateral"):
        zap.migrate(0, 2, 10, DEBT, 0, sender=borrower)
    add_market(token, ERC20_MOCK_DEPLOYER.deploy(18))
    with boa.reverts("Wrong borrowed"):
        zap.migrate(0, 3, 10, DEBT, 0, sender=borrower)
    with boa.reverts():
        zap.migrate(1, 1, 10, DEBT, 0, sender=borrower)


def test_unsolicited_callback(zap, borrower, destination):
    with boa.reverts("Unexpected callback"):
        zap.callback_deposit(
            borrower, 0, 0, DEBT, b"", sender=destination["controller"].address
        )


def test_other_user_approvals_unused(zap, borrower, source, destination):
    # The approvals of one borrower give another caller nothing to move.
    caller = boa.env.generate_address("caller")
    before = source["controller"].user_state(borrower)
    with boa.reverts():
        zap.migrate(0, 1, 10, DEBT, 0, sender=caller)
    assert source["controller"].user_state(borrower) == before


def test_in_liquidation(zap, source, asset, token):
    old = source["controller"]
    borrower = boa.env.generate_address("soft_liquidated_borrower")
    # Small enough for the vault liquidity to cover the maximum debt.
    amount = 10**17
    debt = old.max_borrowable(amount, 10, borrower)
    amm = source["amm"]
    with boa.env.prank(borrower):
        boa.deal(token, borrower, amount)
        token.approve(old, amount)
        old.create_loan(amount, debt, 10)
        asset.approve(amm, debt)
        amm.exchange(0, 1, debt // 2, 0, borrower)
        assert old.user_state(borrower)[1] > 0
        with boa.reverts("In liquidation"):
            zap.migrate(0, 1, 10, debt, 0)


def test_accrued_interest(zap, borrower, source, destination):
    old, new = source["controller"], destination["controller"]
    boa.env.time_travel(30 * 86400)
    accrued = old.debt(borrower)
    assert accrued > DEBT
    with boa.reverts("Invalid debt"):
        zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)
    zap.migrate(0, 1, 10, accrued, 0, sender=borrower)
    assert new.debt(borrower) == accrued
    assert old.debt(borrower) == 0


def test_factories_in_order(legacy_factory, factory):
    with boa.reverts():
        MIGRATION_ZAP_LEND_DEPLOYER.deploy(factory, legacy_factory)
