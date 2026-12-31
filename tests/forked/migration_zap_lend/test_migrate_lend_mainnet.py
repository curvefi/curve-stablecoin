"""Migrate positions created on an Ethereum fork from real V1 lending markets to V2 ones."""

import json
from pathlib import Path

import boa
import pytest
from eth_account import Account

from tests.forked.settings import WEB3_PROVIDER_URL
from tests.utils import filter_logs
from tests.utils.deployers import (
    BASE_CONTRACT_PATH,
    CONSTANT_MONETARY_POLICY_LENDING_DEPLOYER,
    GAUGE_FACTORY_MOCK_DEPLOYER,
    GAUGE_MOCK_DEPLOYER,
    MIGRATION_ZAP_LEND_DEPLOYER,
)
from tests.utils.migration import encode_migration, sign_permit

INTERFACES_PATH = BASE_CONTRACT_PATH / "interfaces"

LEGACY_FACTORY = "0xeA6876DDE9e3467564acBeE1Ed5bac88783205E0"
FACTORY = json.loads(Path("deployments/llamalend/ethereum/factory.jsonc").read_text())[
    "contracts"
]["factory"]
DEBT = 1000 * 10**18

LEGACY_FACTORY_ABI = """
@external
@view
def controllers(_id: uint256) -> address: ...
@external
@view
def vaults(_id: uint256) -> address: ...
@external
@view
def amms(_id: uint256) -> address: ...
@external
@view
def gauges(_id: uint256) -> address: ...
@external
@view
def borrowed_tokens(_id: uint256) -> address: ...
@external
@view
def collateral_tokens(_id: uint256) -> address: ...
"""
LEGACY_CONTROLLER_ABI = """
@external
def create_loan(collateral: uint256, debt: uint256, bands: uint256): ...
@external
@view
def min_collateral(debt: uint256, bands: uint256) -> uint256: ...
@external
@view
def loans(i: uint256) -> address: ...
@external
def approve(spender: address, allow: bool): ...
@external
@view
def max_borrowable(collateral: uint256, bands: uint256) -> uint256: ...
@external
@view
def debt(user: address) -> uint256: ...
@external
@view
def user_state(user: address) -> uint256[4]: ...
"""
TOKEN_ABI = """
@external
def approve(spender: address, amount: uint256) -> bool: ...
@external
@view
def balanceOf(user: address) -> uint256: ...
@external
@view
def allowance(owner: address, spender: address) -> uint256: ...
@external
@view
def nonces(owner: address) -> uint256: ...
@external
@view
def DOMAIN_SEPARATOR() -> bytes32: ...
"""
LEGACY_GAUGE_ABI = (
    TOKEN_ABI
    + """
@external
def deposit(_value: uint256): ...
"""
)


@pytest.fixture(scope="module")
def legacy_factory():
    with boa.fork(WEB3_PROVIDER_URL, block_identifier=26_737_000, allow_dirty=True):
        yield boa.loads_vyi(LEGACY_FACTORY_ABI).at(LEGACY_FACTORY)


@pytest.fixture(scope="module")
def factory(legacy_factory):
    return boa.load_vyi(INTERFACES_PATH / "ILendFactory.vyi").at(FACTORY)


@pytest.fixture(scope="module")
def gauge_factory(factory):
    # The V2 gauges are not deployed at the fork block, so the V2 side is a mock.
    return GAUGE_FACTORY_MOCK_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def zap(factory, gauge_factory):
    return MIGRATION_ZAP_LEND_DEPLOYER.deploy(LEGACY_FACTORY, FACTORY, gauge_factory)


def _new_market(legacy_factory, factory, from_id: int) -> int:
    """Create the V2 market that a V1 market without a V2 pair migrates to."""
    amm = boa.load_vyi(INTERFACES_PATH / "IAMM.vyi").at(legacy_factory.amms(from_id))
    borrowed = legacy_factory.borrowed_tokens(from_id)
    policy = CONSTANT_MONETARY_POLICY_LENDING_DEPLOYER.deploy(borrowed, 0, 10**10)
    to_id = factory.market_count()
    _, controller, _ = factory.create(
        borrowed,
        legacy_factory.collateral_tokens(from_id),
        amm.A(),
        amm.fee(),
        11 * 10**16,
        8 * 10**16,
        amm.price_oracle_contract(),
        policy,
        2**256 - 1,
    )
    configurator = boa.load_vyi(INTERFACES_PATH / "IConfigurator.vyi").at(
        boa.load_vyi(INTERFACES_PATH / "IController.vyi").at(controller).configurator()
    )
    configurator.set_borrow_cap(controller, 10 * DEBT, sender=factory.admin())
    return to_id


# One V1 market for each deployed controller version that holds loans. The sfrxUSD market
# has a BorrowFreeze policy, so its borrower is an existing one: loans(4) at the fork block.
# WETH has no permit. The lender leaves the V1 gauge by permit and enters a V2 gauge.
@pytest.mark.parametrize(
    "from_id, to_id, loan_id, permit",
    [(1, None, None, False), (17, 0, None, True), (28, 1, 4, False)],
    ids=["WETH-use_eth", "sDOLA-permit", "sfrxUSD-frozen"],
)
def test_lender_then_borrower(
    legacy_factory, factory, gauge_factory, zap, from_id, to_id, loan_id, permit
):
    if to_id is None:
        to_id = _new_market(legacy_factory, factory, from_id)
    market = factory.markets(to_id)
    old = boa.loads_vyi(LEGACY_CONTROLLER_ABI).at(legacy_factory.controllers(from_id))
    new = boa.load_vyi(INTERFACES_PATH / "IController.vyi").at(market.controller)
    new_amm = boa.load_vyi(INTERFACES_PATH / "IAMM.vyi").at(market.amm)
    old_vault, new_vault = (
        boa.load_vyi(INTERFACES_PATH / "IVault.vyi").at(vault)
        for vault in (legacy_factory.vaults(from_id), market.vault)
    )
    old_gauge = boa.loads_vyi(LEGACY_GAUGE_ABI).at(legacy_factory.gauges(from_id))
    new_gauge = GAUGE_MOCK_DEPLOYER.deploy(new_vault.address)
    gauge_factory.set_gauge(new_vault.address, new_gauge.address)
    asset = boa.loads_vyi(TOKEN_ABI).at(legacy_factory.borrowed_tokens(from_id))
    token = boa.loads_vyi(TOKEN_ABI).at(legacy_factory.collateral_tokens(from_id))
    assert (market.borrowed_token, market.collateral_token) == (
        asset.address,
        token.address,
    )

    lender_account = Account.create()
    lender = lender_account.address
    boa.env.set_balance(lender, 10**18)
    deposit = 2 * DEBT
    boa.deal(asset, lender, deposit, adjust_supply=False)
    asset.approve(old_vault.address, deposit, sender=lender)
    old_vault.deposit(deposit, sender=lender)
    shares = old_vault.balanceOf(lender)
    old_vault.approve(old_gauge.address, shares, sender=lender)
    old_gauge.deposit(shares, sender=lender)
    assert (old_vault.balanceOf(lender), old_gauge.balanceOf(lender)) == (0, shares)

    if loan_id is None:
        account = Account.create()
        borrower = account.address
        boa.env.set_balance(borrower, 10**18)
        amount = 2 * old.min_collateral(DEBT, 10)
        # Leave collateral in the wallet to distinguish the released amount from its balance.
        boa.deal(token, borrower, 2 * amount, adjust_supply=False)
        token.approve(old.address, amount, sender=borrower)
        old.create_loan(amount, DEBT, 10, sender=borrower)
    else:
        borrower = old.loans(loan_id)
        amount = old.user_state(borrower)[0]
    principal = old.debt(borrower)
    boa.env.time_travel(3600)
    v1_debt = old.debt(borrower)
    assert v1_debt > principal
    wallet = [t.balanceOf(borrower) for t in (token, asset)]

    assets = old_vault.previewRedeem(shares)
    expected = new_vault.previewDeposit(assets)
    liquidity = new.available_balance()
    signature = sign_permit(old_gauge, lender_account.key, zap.address, shares)
    assert (
        zap.migrate_shares(
            from_id, to_id, shares, expected, True, True, signature, sender=lender
        )
        == expected
    )
    (event,) = filter_logs(zap, "MigrateShares")
    assert (event.assets, event.shares) == (assets, expected)
    assert assets >= deposit
    assert old_vault.balanceOf(lender) == old_gauge.balanceOf(lender) == 0
    assert (new_vault.balanceOf(lender), new_gauge.balanceOf(lender)) == (0, expected)
    assert new.available_balance() == liquidity + assets
    for share in (asset, old_vault, new_vault, old_gauge, new_gauge):
        assert share.balanceOf(zap.address) == 0
    assert asset.allowance(zap.address, new_vault.address) == 0
    assert new_vault.allowance(zap.address, new_gauge.address) == 0
    assert old_gauge.allowance(lender, zap.address) == 0

    debt = v1_debt + v1_debt // 1000
    if permit:
        signature = sign_permit(token, account.key, new.address, amount)
        data = encode_migration(from_id, to_id, new_amm.price_oracle(), signature)
    else:
        token.approve(new.address, amount, sender=borrower)
        data = encode_migration(from_id, to_id, new_amm.price_oracle())
    with boa.reverts("Invalid debt"):
        new.create_loan(
            amount, v1_debt - 1, 10, borrower, zap.address, data, sender=borrower
        )
    ether = boa.env.get_balance(borrower)
    new.create_loan(amount, debt, 10, borrower, zap.address, data, sender=borrower)
    (event,) = filter_logs(zap, "Migrate", new._computation)
    assert (event.user, event.source, event.destination) == (
        borrower,
        old.address,
        new.address,
    )
    assert (event.collateral, event.debt) == (amount, debt)
    assert old.user_state(borrower)[:3] == [0, 0, 0]
    assert new.user_state(borrower) == [amount, 0, debt, 10]
    assert [t.balanceOf(borrower) for t in (token, asset)] == [
        wallet[0],
        wallet[1] + debt - v1_debt,
    ]
    assert boa.env.get_balance(borrower) == ether
    assert token.balanceOf(zap.address) == asset.balanceOf(zap.address) == 0
    assert token.allowance(borrower, zap.address) == 0
    assert token.allowance(borrower, new.address) == 0
    assert asset.allowance(zap.address, old.address) == 0
    assert not new.approval(borrower, zap.address)


def test_soft_liquidated(legacy_factory, factory, zap):
    """V1 repays a loan with borrowed tokens in its bands only for an approved address.
    The sreUSD market runs the V1 controller version that has approvals."""
    from_id = 41
    to_id = _new_market(legacy_factory, factory, from_id)
    market = factory.markets(to_id)
    old = boa.loads_vyi(LEGACY_CONTROLLER_ABI).at(legacy_factory.controllers(from_id))
    amm = boa.load_vyi(INTERFACES_PATH / "IAMM.vyi").at(legacy_factory.amms(from_id))
    new = boa.load_vyi(INTERFACES_PATH / "IController.vyi").at(market.controller)
    new_vault = boa.load_vyi(INTERFACES_PATH / "IVault.vyi").at(market.vault)
    asset = boa.loads_vyi(TOKEN_ABI).at(legacy_factory.borrowed_tokens(from_id))
    token = boa.loads_vyi(TOKEN_ABI).at(legacy_factory.collateral_tokens(from_id))

    lender, trader = (boa.env.generate_address(name) for name in ("lender", "trader"))
    boa.deal(asset, lender, 2 * DEBT, adjust_supply=False)
    asset.approve(new_vault.address, 2 * DEBT, sender=lender)
    new_vault.deposit(2 * DEBT, sender=lender)

    borrower = boa.env.generate_address("borrower")
    amount = old.min_collateral(DEBT, 10)
    boa.deal(token, borrower, 2 * amount, adjust_supply=False)
    token.approve(old.address, amount, sender=borrower)
    old.create_loan(
        amount, old.max_borrowable(amount, 10) * 99 // 100, 10, sender=borrower
    )
    boa.deal(asset, trader, 10**26, adjust_supply=False)
    asset.approve(amm.address, 10**26, sender=trader)
    for _ in range(100):
        if old.user_state(borrower)[1] > 0:
            break
        amm.exchange(0, 1, 10**23, 0, trader, sender=trader)
    collateral, in_bands, v1_debt, _ = old.user_state(borrower)
    assert in_bands > 0 and collateral > 0

    # V2 takes the returned collateral and the spare collateral of the wallet.
    token.approve(new.address, collateral + amount, sender=borrower)
    loan = (collateral + amount, v1_debt, 10, borrower, zap.address)
    data = encode_migration(from_id, to_id)
    with boa.reverts():
        new.create_loan(*loan, data, sender=borrower)

    old.approve(zap.address, True, sender=borrower)
    balance = asset.balanceOf(borrower)
    new.create_loan(*loan, data, sender=borrower)
    assert old.debt(borrower) == 0
    assert new.user_state(borrower) == [collateral + amount, 0, v1_debt, 10]
    assert token.balanceOf(borrower) == 0
    assert asset.balanceOf(borrower) == balance + in_bands
    assert token.balanceOf(zap.address) == asset.balanceOf(zap.address) == 0
    # V1 takes the whole debt from the zap, so no allowance is left.
    assert asset.allowance(zap.address, old.address) == 0
