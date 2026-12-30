import boa
import pytest

from tests.integration.migration_zap_lend.conftest import DEBT, SEED
from tests.utils import filter_logs
from tests.utils.deployers import ERC20_MOCK_DEPLOYER

DEPOSIT = 500 * 10**18


def test_move_shares(zap, lender, source, destination, asset):
    old, new = source["vault"], destination["vault"]
    shares = old.balanceOf(lender)
    assets = old.previewRedeem(shares)
    expected = new.previewDeposit(assets)
    minted = zap.migrate_shares(0, 1, shares, expected, sender=lender)
    (event,) = filter_logs(zap, "MigrateShares")
    assert (event.user, event.source, event.destination) == (
        lender,
        old.address,
        new.address,
    )
    assert (event.assets, event.shares) == (assets, minted)
    assert minted == expected == new.balanceOf(lender)
    assert old.balanceOf(lender) == 0
    assert new.convertToAssets(minted) == pytest.approx(DEPOSIT, abs=1)
    assert asset.balanceOf(lender) == asset.balanceOf(zap) == 0
    assert asset.allowance(zap, new) == 0


def test_part_of_shares(zap, lender, source, destination):
    old, new = source["vault"], destination["vault"]
    shares = old.balanceOf(lender)
    zap.migrate_shares(0, 1, shares // 4, 0, sender=lender)
    assert old.balanceOf(lender) == shares - shares // 4
    assert new.convertToAssets(new.balanceOf(lender)) == pytest.approx(
        DEPOSIT // 4, abs=1
    )


@pytest.mark.parametrize(
    "failure", ["slippage", "allowance", "illiquid", "supply_limit", "shares"]
)
def test_atomic_revert(failure, zap, lender, source, destination, asset, token, admin):
    old, new = source["vault"], destination["vault"]
    shares = old.balanceOf(lender)
    min_shares = 0
    if failure == "slippage":
        min_shares = new.previewDeposit(old.previewRedeem(shares)) + 1
    if failure == "allowance":
        old.approve(zap, shares - 1, sender=lender)
    if failure == "illiquid":
        # A borrower holds the assets, so the V1 vault cannot pay the lender.
        old.withdraw(SEED // 2, sender=admin)
        whale = boa.env.generate_address("whale")
        with boa.env.prank(whale):
            boa.deal(token, whale, 10**18)
            token.approve(source["controller"], 10**18)
            source["controller"].create_loan(10**18, SEED - DEBT, 10)
    if failure == "supply_limit":
        new.set_max_supply(new.totalAssets() + DEPOSIT - 1, sender=admin)
    if failure == "shares":
        shares += 1
    before = (old.balanceOf(lender), old.totalAssets(), new.totalAssets())
    with boa.reverts():
        zap.migrate_shares(0, 1, shares, min_shares, sender=lender)
    assert before == (old.balanceOf(lender), old.totalAssets(), new.totalAssets())
    assert new.balanceOf(lender) == asset.balanceOf(zap) == 0


def test_any_collateral_same_asset(zap, lender, source, add_market, asset):
    # A lender only needs the same asset. The collateral of the V2 market is free.
    other = add_market(ERC20_MOCK_DEPLOYER.deploy(18), asset)
    shares = source["vault"].balanceOf(lender)
    zap.migrate_shares(0, 2, shares, 0, sender=lender)
    assert other["vault"].balanceOf(lender) > 0


def test_wrong_asset(zap, lender, source, add_market, token):
    add_market(token, ERC20_MOCK_DEPLOYER.deploy(18))
    with boa.reverts("Wrong asset"):
        zap.migrate_shares(0, 2, source["vault"].balanceOf(lender), 0, sender=lender)


def test_other_user_approvals_unused(zap, lender, source):
    caller = boa.env.generate_address("caller")
    shares = source["vault"].balanceOf(lender)
    with boa.reverts():
        zap.migrate_shares(0, 1, shares, 0, sender=caller)
    assert source["vault"].balanceOf(lender) == shares


def test_lenders_and_borrower_leave_v1(
    zap, lender, borrower, source, destination, asset, admin
):
    """Lenders fund V2, the borrower refinances into it, and V1 can pay everyone."""
    old, new = source["vault"], destination["vault"]
    # V2 starts empty: the borrower cannot move before a lender does.
    new.redeem(new.balanceOf(admin), sender=admin)
    with boa.reverts():
        zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)

    zap.migrate_shares(0, 1, old.balanceOf(lender), 0, sender=lender)
    zap.migrate(0, 1, 10, DEBT, 0, sender=borrower)
    assert source["controller"].total_debt() == 0
    assert destination["controller"].debt(borrower) == DEBT

    # The repayment returned the assets to V1, so the last lender leaves too.
    old.approve(zap, 2**256 - 1, sender=admin)
    zap.migrate_shares(0, 1, old.balanceOf(admin), 0, sender=admin)
    assert old.totalSupply() == 0
    assert asset.balanceOf(source["controller"]) == source["controller"].admin_fees()
