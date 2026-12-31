import boa
import pytest

from tests.integration.migration_zap_lend.conftest import DEBT, SEED
from tests.utils import filter_logs
from tests.utils.deployers import ERC20_MOCK_DEPLOYER, MIGRATION_ZAP_LEND_DEPLOYER
from tests.utils.migration import encode_migration, sign_permit

COLLATERAL = 10**18


def test_refinance_with_permit(
    zap, account, borrower, source, destination, token, asset
):
    old, new = source["controller"], destination["controller"]
    balances = [t.balanceOf(borrower) for t in (token, asset)]
    liquidity = [m["controller"].available_balance() for m in (source, destination)]
    permit = sign_permit(token, account.key, new.address, COLLATERAL)
    data = encode_migration(0, 1, permit=permit)
    new.create_loan(COLLATERAL, DEBT, 12, borrower, zap, data, sender=borrower)
    (event,) = filter_logs(zap, "Migrate", new._computation)
    assert (event.user, event.source, event.destination) == (
        borrower,
        old.address,
        new.address,
    )
    assert (event.collateral, event.debt) == (COLLATERAL, DEBT)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower) == [COLLATERAL, 0, DEBT, 12]
    assert [t.balanceOf(borrower) for t in (token, asset)] == balances
    assert [m["controller"].available_balance() for m in (source, destination)] == [
        liquidity[0] + DEBT,
        liquidity[1] - DEBT,
    ]
    assert token.balanceOf(zap) == asset.balanceOf(zap) == 0
    assert token.allowance(borrower, new) == token.allowance(borrower, zap) == 0
    assert asset.allowance(zap, old) == 0
    assert not new.approval(borrower, zap)


def test_refinance_with_approval(zap, borrower, source, destination, token):
    old, new = source["controller"], destination["controller"]
    token.approve(new, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower) == [COLLATERAL, 0, DEBT, 10]


def test_into_existing_v2_loan(zap, borrower, source, destination, token, asset):
    """V2 borrow_more sends the same callback, so the V1 loan joins a V2 loan."""
    old, new = source["controller"], destination["controller"]
    token.approve(new, 2 * COLLATERAL, sender=borrower)
    new.create_loan(COLLATERAL, DEBT, 10, sender=borrower)
    balance = asset.balanceOf(borrower)
    data = encode_migration(0, 1)
    new.borrow_more(COLLATERAL, DEBT, borrower, zap, data, sender=borrower)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower) == [2 * COLLATERAL, 0, 2 * DEBT, 10]
    assert asset.balanceOf(borrower) == balance
    assert token.balanceOf(zap) == asset.balanceOf(zap) == 0


def test_permit_submitted_by_someone_else(zap, account, borrower, destination, token):
    new = destination["controller"]
    permit = sign_permit(token, account.key, new.address, COLLATERAL)
    token.permit(borrower, new, COLLATERAL, *permit)
    data = encode_migration(0, 1, permit=permit)
    new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert new.user_state(borrower)[0] == COLLATERAL


def test_permit_for_another_amount(zap, account, borrower, destination, token):
    new = destination["controller"]
    permit = sign_permit(token, account.key, new.address, COLLATERAL - 1)
    data = encode_migration(0, 1, permit=permit)
    with boa.reverts("Permit failed"):
        new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)


def test_interest_margin_returns_to_borrower(
    zap, borrower, source, destination, token, asset
):
    old, new = source["controller"], destination["controller"]
    boa.env.time_travel(30 * 86400)
    accrued = old.debt(borrower)
    assert accrued > DEBT
    token.approve(new, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    with boa.reverts("Invalid debt"):
        new.create_loan(
            COLLATERAL, accrued - 1, 10, borrower, zap, data, sender=borrower
        )

    margin = accrued // 1000
    balance = asset.balanceOf(borrower)
    new.create_loan(
        COLLATERAL, accrued + margin, 10, borrower, zap, data, sender=borrower
    )
    assert old.debt(borrower) == 0
    assert new.debt(borrower) == accrued + margin
    assert asset.balanceOf(borrower) == balance + margin
    assert asset.balanceOf(zap) == 0


def test_min_price(zap, borrower, destination, token, price_oracle, admin):
    new, amm = destination["controller"], destination["amm"]
    token.approve(new, COLLATERAL, sender=borrower)
    price = amm.price_oracle()
    with boa.reverts("Low price"):
        new.create_loan(
            COLLATERAL,
            DEBT,
            10,
            borrower,
            zap,
            encode_migration(0, 1, min_price=price + 1),
            sender=borrower,
        )
    data = encode_migration(0, 1, min_price=price)
    with boa.env.anchor():
        new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)

    price_oracle.set_price(price_oracle.price() * 9 // 10, sender=admin)
    assert amm.price_oracle() < price
    with boa.reverts("Low price"):
        new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)


def test_extra_v1_collateral_stays_in_wallet(zap, borrower, source, destination, token):
    old, new = source["controller"], destination["controller"]
    token.approve(old, 1, sender=borrower)
    old.add_collateral(1, sender=borrower)
    balance = token.balanceOf(borrower)
    token.approve(new, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert new.user_state(borrower)[0] == COLLATERAL
    assert token.balanceOf(borrower) == balance + 1
    assert token.balanceOf(zap) == 0


@pytest.mark.parametrize(
    "failure", ["allowance", "collateral", "existing", "no_loan", "liquidity", "cap"]
)
def test_atomic_revert(
    failure, zap, borrower, source, destination, token, asset, configurator, admin
):
    old, new = source["controller"], destination["controller"]
    user = borrower
    collateral = COLLATERAL
    if failure != "allowance":
        token.approve(new, 3 * COLLATERAL, sender=borrower)
    if failure == "collateral":
        # V1 returns less than V2 takes and the wallet cannot cover the difference.
        token.transfer(boa.env.generate_address(), 2 * COLLATERAL, sender=borrower)
        collateral += 1
    if failure == "existing":
        new.create_loan(COLLATERAL, DEBT, 10, sender=borrower)
    if failure == "no_loan":
        user = boa.env.generate_address("without_v1_loan")
        boa.deal(token, user, COLLATERAL)
        token.approve(new, COLLATERAL, sender=user)
    if failure == "liquidity":
        # Lenders left the V2 vault with less than the debt.
        destination["vault"].withdraw(SEED - DEBT + 1, sender=admin)
    if failure == "cap":
        configurator.set_borrow_cap(new, DEBT - 1, sender=admin)
    before = (
        old.user_state(borrower),
        new.debt(user),
        token.balanceOf(user),
        asset.balanceOf(user),
    )
    with boa.reverts():
        new.create_loan(
            collateral, DEBT, 10, user, zap, encode_migration(0, 1), sender=user
        )
    assert before == (
        old.user_state(borrower),
        new.debt(user),
        token.balanceOf(user),
        asset.balanceOf(user),
    )
    assert token.balanceOf(zap) == asset.balanceOf(zap) == 0


def test_wrong_markets(zap, borrower, destination, add_market, token, asset):
    new = destination["controller"]
    other_collateral = ERC20_MOCK_DEPLOYER.deploy(18)
    other = add_market(other_collateral, asset)["controller"]
    boa.deal(other_collateral, borrower, COLLATERAL)
    other_collateral.approve(other, COLLATERAL, sender=borrower)
    with boa.reverts("Wrong collateral"):
        other.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, encode_migration(0, 2), sender=borrower
        )

    other_asset = ERC20_MOCK_DEPLOYER.deploy(18)
    other = add_market(token, other_asset)["controller"]
    token.approve(other, COLLATERAL, sender=borrower)
    with boa.reverts("Wrong borrowed"):
        other.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, encode_migration(0, 3), sender=borrower
        )

    token.approve(new, COLLATERAL, sender=borrower)
    with boa.reverts("Wrong controller"):
        new.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, encode_migration(0, 2), sender=borrower
        )
    with boa.reverts():
        # The V1 factory has one market.
        new.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, encode_migration(1, 1), sender=borrower
        )


def test_direct_call(zap, borrower, source, destination):
    data = encode_migration(0, 1)
    with boa.reverts("Wrong controller"):
        zap.callback_deposit(borrower, 0, COLLATERAL, DEBT, data, sender=borrower)
    # The zap holds nothing, so a call outside create_loan cannot repay.
    with boa.reverts():
        zap.callback_deposit(
            borrower,
            0,
            COLLATERAL,
            DEBT,
            data,
            sender=destination["controller"].address,
        )
    assert source["controller"].debt(borrower) == DEBT


def test_loan_for_another_user(zap, borrower, source, destination, token):
    """An approved operator supplies the collateral; the V1 collateral returns to the borrower."""
    old, new = source["controller"], destination["controller"]
    operator = boa.env.generate_address("operator")
    boa.deal(token, operator, COLLATERAL)
    token.approve(new, COLLATERAL, sender=operator)
    data = encode_migration(0, 1)
    with boa.reverts():
        new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=operator)

    new.approve(operator, True, sender=borrower)
    balance = token.balanceOf(borrower)
    new.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=operator)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower)[:3] == [COLLATERAL, 0, DEBT]
    assert token.balanceOf(borrower) == balance + COLLATERAL
    assert token.balanceOf(operator) == 0


def test_factories_in_order(legacy_factory, factory, gauge_factory):
    with boa.reverts():
        MIGRATION_ZAP_LEND_DEPLOYER.deploy(factory, legacy_factory, gauge_factory)
