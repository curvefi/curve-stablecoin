import boa
import pytest

from tests.integration.migration_zap_mint.conftest import DEBT
from tests.utils import filter_logs
from tests.utils.deployers import ERC20_MOCK_DEPLOYER
from tests.utils.migration import encode_migration, sign_permit

COLLATERAL = 10**18


@pytest.fixture(scope="module")
def amm(destination):
    return boa.load_vyi("curve_stablecoin/interfaces/IAMM.vyi").at(destination.amm())


def test_refinance_with_permit(
    zap, account, borrower, source, destination, token, stablecoin
):
    balances = [t.balanceOf(borrower) for t in (token, stablecoin)]
    permit = sign_permit(token, account.key, destination.address, COLLATERAL)
    data = encode_migration(0, 1, permit=permit)
    destination.create_loan(COLLATERAL, DEBT, 12, borrower, zap, data, sender=borrower)
    (event,) = filter_logs(zap, "Migrate", destination._computation)
    assert (event.user, event.source, event.destination) == (
        borrower,
        source.address,
        destination.address,
    )
    assert (event.collateral, event.debt) == (COLLATERAL, DEBT)
    assert source.debt(borrower) == 0
    assert destination.user_state(borrower) == [COLLATERAL, 0, DEBT, 12]
    assert [t.balanceOf(borrower) for t in (token, stablecoin)] == balances
    assert token.balanceOf(zap) == stablecoin.balanceOf(zap) == 0
    assert token.allowance(borrower, destination) == token.allowance(borrower, zap) == 0
    assert stablecoin.allowance(zap, source) == 0
    assert not destination.approval(borrower, zap)


def test_refinance_with_approval(zap, borrower, source, destination, token):
    token.approve(destination, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    destination.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert source.debt(borrower) == 0
    assert destination.user_state(borrower) == [COLLATERAL, 0, DEBT, 10]


def test_into_existing_v2_loan(zap, borrower, source, destination, token, stablecoin):
    """V2 borrow_more sends the same callback, so the V1 loan joins a V2 loan."""
    token.approve(destination, 2 * COLLATERAL, sender=borrower)
    destination.create_loan(COLLATERAL, DEBT, 10, sender=borrower)
    balance = stablecoin.balanceOf(borrower)
    data = encode_migration(0, 1)
    destination.borrow_more(COLLATERAL, DEBT, borrower, zap, data, sender=borrower)
    assert source.debt(borrower) == 0
    assert destination.user_state(borrower) == [2 * COLLATERAL, 0, 2 * DEBT, 10]
    assert stablecoin.balanceOf(borrower) == balance
    assert token.balanceOf(zap) == stablecoin.balanceOf(zap) == 0


def test_permit_submitted_by_someone_else(zap, account, borrower, destination, token):
    permit = sign_permit(token, account.key, destination.address, COLLATERAL)
    token.permit(borrower, destination, COLLATERAL, *permit)
    data = encode_migration(0, 1, permit=permit)
    destination.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert destination.user_state(borrower)[0] == COLLATERAL


def test_permit_for_another_amount(zap, account, borrower, destination, token):
    permit = sign_permit(token, account.key, destination.address, COLLATERAL - 1)
    data = encode_migration(0, 1, permit=permit)
    with boa.reverts("Permit failed"):
        destination.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower
        )


def test_interest_margin_returns_to_borrower(
    zap, borrower, source, destination, token, stablecoin, mint_monetary_policy, admin
):
    mint_monetary_policy.set_rate(10**9, sender=admin)
    source.save_rate()
    boa.env.time_travel(86400)
    accrued = source.debt(borrower)
    assert accrued > DEBT
    token.approve(destination, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    with boa.reverts("Invalid debt"):
        destination.create_loan(
            COLLATERAL, accrued - 1, 10, borrower, zap, data, sender=borrower
        )

    margin = accrued // 1000
    balance = stablecoin.balanceOf(borrower)
    destination.create_loan(
        COLLATERAL, accrued + margin, 10, borrower, zap, data, sender=borrower
    )
    assert source.debt(borrower) == 0
    assert destination.debt(borrower) == accrued + margin
    assert stablecoin.balanceOf(borrower) == balance + margin
    assert stablecoin.balanceOf(zap) == 0


def test_min_price(zap, borrower, destination, token, amm, price_oracle, admin):
    token.approve(destination, COLLATERAL, sender=borrower)
    price = amm.price_oracle()
    with boa.reverts("Low price"):
        destination.create_loan(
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
        destination.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower
        )

    price_oracle.set_price(price_oracle.price() * 9 // 10, sender=admin)
    assert amm.price_oracle() < price
    with boa.reverts("Low price"):
        destination.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower
        )


def test_extra_v1_collateral_stays_in_wallet(zap, borrower, source, destination, token):
    token.approve(source, 1, sender=borrower)
    source.add_collateral(1, sender=borrower)
    balance = token.balanceOf(borrower)
    token.approve(destination, COLLATERAL, sender=borrower)
    data = encode_migration(0, 1)
    destination.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=borrower)
    assert destination.user_state(borrower)[0] == COLLATERAL
    assert token.balanceOf(borrower) == balance + 1
    assert token.balanceOf(zap) == 0


@pytest.mark.parametrize("failure", ["allowance", "collateral", "existing", "no_loan"])
def test_atomic_revert(failure, zap, borrower, source, destination, token, stablecoin):
    user = borrower
    collateral = COLLATERAL
    if failure != "allowance":
        token.approve(destination, 3 * COLLATERAL, sender=borrower)
    if failure == "collateral":
        # V1 returns less than V2 takes and the wallet cannot cover the difference.
        token.transfer(boa.env.generate_address(), 2 * COLLATERAL, sender=borrower)
        collateral += 1
    if failure == "existing":
        destination.create_loan(COLLATERAL, DEBT, 10, sender=borrower)
    if failure == "no_loan":
        user = boa.env.generate_address("without_v1_loan")
        boa.deal(token, user, COLLATERAL)
        token.approve(destination, COLLATERAL, sender=user)
    before = (
        source.user_state(borrower),
        destination.debt(user),
        token.balanceOf(user),
        stablecoin.balanceOf(user),
    )
    with boa.reverts():
        destination.create_loan(
            collateral, DEBT, 10, user, zap, encode_migration(0, 1), sender=user
        )
    assert before == (
        source.user_state(borrower),
        destination.debt(user),
        token.balanceOf(user),
        stablecoin.balanceOf(user),
    )
    assert token.balanceOf(zap) == stablecoin.balanceOf(zap) == 0


def test_wrong_markets(zap, borrower, source, destination, add_market, token):
    other_collateral = ERC20_MOCK_DEPLOYER.deploy(18)
    other = add_market(other_collateral)
    boa.deal(other_collateral, borrower, COLLATERAL)
    other_collateral.approve(other, COLLATERAL, sender=borrower)
    with boa.reverts("Wrong collateral"):
        other.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, encode_migration(0, 2), sender=borrower
        )

    token.approve(destination, COLLATERAL, sender=borrower)
    for from_id, to_id, reason in (
        (1, 1, "Wrong direction"),
        (0, 0, "Wrong direction"),
        (0, 2, "Wrong controller"),
    ):
        with boa.reverts(reason):
            destination.create_loan(
                COLLATERAL,
                DEBT,
                10,
                borrower,
                zap,
                encode_migration(from_id, to_id),
                sender=borrower,
            )


def test_direct_call(zap, borrower, source, destination):
    data = encode_migration(0, 1)
    with boa.reverts("Wrong controller"):
        zap.callback_deposit(borrower, 0, COLLATERAL, DEBT, data, sender=borrower)
    # The zap holds nothing, so a call outside create_loan cannot repay.
    with boa.reverts():
        zap.callback_deposit(
            borrower, 0, COLLATERAL, DEBT, data, sender=destination.address
        )
    assert source.debt(borrower) == DEBT


def test_loan_for_another_user(zap, borrower, source, destination, token):
    """An approved operator supplies the collateral; the V1 collateral returns to the borrower."""
    operator = boa.env.generate_address("operator")
    boa.deal(token, operator, COLLATERAL)
    token.approve(destination, COLLATERAL, sender=operator)
    data = encode_migration(0, 1)
    with boa.reverts():
        destination.create_loan(
            COLLATERAL, DEBT, 10, borrower, zap, data, sender=operator
        )

    destination.approve(operator, True, sender=borrower)
    balance = token.balanceOf(borrower)
    destination.create_loan(COLLATERAL, DEBT, 10, borrower, zap, data, sender=operator)
    assert source.debt(borrower) == 0
    assert destination.user_state(borrower)[:3] == [COLLATERAL, 0, DEBT]
    assert token.balanceOf(borrower) == balance + COLLATERAL
    assert token.balanceOf(operator) == 0
