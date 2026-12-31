"""Rehearse DAO activation and migrate V1 positions created on an Ethereum fork."""

import boa
import pytest
from eth_account import Account

from scripts.deploy.mint.blueprints import ROOT
from scripts.deploy.mint.deploy import (
    FACTORY,
    PROXY,
    PROXY_ABI,
    Market,
    deploy,
    rehearse,
)
from tests.forked.settings import WEB3_PROVIDER_URL
from tests.utils import filter_logs
from tests.utils.migration import encode_migration, sign_permit

V1 = """
@external
def create_loan(collateral: uint256, debt: uint256, bands: uint256): ...
@external
def add_collateral(collateral: uint256, _for: address): ...
@external
def approve(_spender: address, _allow: bool): ...
@external
@view
def max_borrowable(collateral: uint256, bands: uint256) -> uint256: ...
"""
TOKEN = """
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
DEBT = 100 * 10**18


@pytest.fixture(scope="module")
def factory():
    with boa.fork(WEB3_PROVIDER_URL, block_identifier=26_699_536, allow_dirty=True):
        yield boa.load_vyi(ROOT / "interfaces/IControllerFactory.vyi").at(FACTORY)


@pytest.fixture(scope="module")
def contracts(factory):
    return deploy()


@pytest.fixture
def activate(factory, contracts):
    """Add the V2 market of a V1 market, as the DAO vote does, and return both sides."""

    def add(index):
        controllers = boa.load_vyi(ROOT / "interfaces/IController.vyi")
        amms = boa.load_vyi(ROOT / "interfaces/IAMM.vyi")
        old = controllers.at(factory.controllers(index))
        amm = amms.at(factory.amms(index))
        market = Market(
            factory.collaterals(index),
            amm.A(),
            amm.fee(),
            amm.price_oracle_contract(),
            old.monetary_policy(),
            old.loan_discount(),
            old.liquidation_discount(),
            10**24,
        )
        proxy = boa.loads_vyi(PROXY_ABI).at(PROXY)
        assert len(rehearse(factory, proxy, contracts, [market])) == 2
        to_id = contracts["first_v2"]
        return (
            old,
            amm,
            controllers.at(factory.controllers(to_id)),
            amms.at(factory.amms(to_id)),
            to_id,
        )

    return add


@pytest.fixture
def zap(contracts):
    return boa.load_partial(ROOT / "zaps/MigrationZapMint.vy").at(contracts["zap"])


@pytest.fixture
def crvusd(factory):
    return boa.loads_vyi(TOKEN).at(factory.stablecoin())


def _borrow(old, token, amount, debt):
    """A new account with a V1 loan and `amount` more collateral in the wallet."""
    account = Account.create()
    boa.env.set_balance(account.address, 10**18)
    boa.deal(token, account.address, 2 * amount, adjust_supply=False)
    token.approve(old.address, amount, sender=account.address)
    boa.loads_vyi(V1).at(old.address).create_loan(
        amount, debt, 10, sender=account.address
    )
    return account


@pytest.mark.parametrize(
    "index, amount, permit, gift",
    [
        (1, 10**18, True, 0),
        (4, 10**18, True, 1),
        (7, 10**8, True, 0),
        (2, 10**8, False, 1),
        (3, 10**18, False, 0),
    ],
    ids=["wstETH-permit", "sfrxETH-permit-gift", "cbBTC-permit", "WBTC-gift", "WETH"],
)
def test_migrate(factory, activate, zap, crvusd, index, amount, permit, gift):
    old, _, new, new_amm, to_id = activate(index)
    token = boa.loads_vyi(TOKEN).at(factory.collaterals(index))
    account = _borrow(old, token, amount, DEBT)
    user = account.address
    factory.set_debt_ceiling(old.address, 0, sender=factory.admin())
    boa.env.time_travel(seconds=3600)
    if gift:
        # Anyone can add collateral to a V1 loan. The surplus stays with the borrower.
        donor = boa.env.generate_address("donor")
        boa.deal(token, donor, gift, adjust_supply=False)
        token.approve(old.address, gift, sender=donor)
        boa.loads_vyi(V1).at(old.address).add_collateral(gift, user, sender=donor)

    v1_debt = old.debt(user)
    assert v1_debt > DEBT
    debt = v1_debt + v1_debt // 1000
    signature = sign_permit(token, account.key, new.address, amount) if permit else None
    if permit:
        data = encode_migration(index, to_id, new_amm.price_oracle(), signature)
    else:
        token.approve(new.address, amount, sender=user)
        data = encode_migration(index, to_id, new_amm.price_oracle())
    ether = boa.env.get_balance(user)
    with boa.reverts("Invalid debt"):
        new.create_loan(amount, v1_debt - 1, 10, user, zap.address, data, sender=user)

    new.create_loan(amount, debt, 10, user, zap.address, data, sender=user)
    (event,) = filter_logs(zap, "Migrate", new._computation)
    assert (event.user, event.source, event.destination) == (
        user,
        old.address,
        new.address,
    )
    assert (event.collateral, event.debt) == (amount, debt)
    assert old.debt(user) == 0
    assert new.user_state(user) == [amount, 0, debt, 10]
    assert token.balanceOf(user) == amount + gift
    assert crvusd.balanceOf(user) == DEBT + debt - v1_debt
    assert boa.env.get_balance(user) == ether
    assert token.balanceOf(zap.address) == crvusd.balanceOf(zap.address) == 0
    assert token.allowance(user, zap.address) == token.allowance(user, new.address) == 0
    assert crvusd.allowance(zap.address, old.address) == 0
    assert not new.approval(user, zap.address)


def test_soft_liquidated(factory, activate, zap, crvusd):
    """V1 repays a loan with crvUSD in its bands only for its owner or, where V1 has
    approvals (markets 6 to 8), for an approved address."""
    index, amount = 7, 10**6
    old, amm, new, _, to_id = activate(index)
    token = boa.loads_vyi(TOKEN).at(factory.collaterals(index))
    v1 = boa.loads_vyi(V1).at(old.address)
    account = _borrow(old, token, amount, v1.max_borrowable(amount, 10) * 99 // 100)
    user = account.address
    trader = boa.env.generate_address("trader")
    boa.deal(crvusd, trader, 10**26, adjust_supply=False)
    crvusd.approve(amm.address, 10**26, sender=trader)
    for _ in range(100):
        if old.user_state(user)[1] > 0:
            break
        amm.exchange(0, 1, 10**23, 0, trader, sender=trader)
    collateral, in_bands, v1_debt, _ = old.user_state(user)
    assert in_bands > 0 and collateral > 0

    # V2 takes the returned collateral and as much again from the wallet.
    loan = (collateral + amount, v1_debt, 10, user, zap.address)
    data = encode_migration(
        index, to_id, permit=sign_permit(token, account.key, new.address, loan[0])
    )
    with boa.reverts():
        new.create_loan(*loan, data, sender=user)

    v1.approve(zap.address, True, sender=user)
    balance = crvusd.balanceOf(user)
    new.create_loan(*loan, data, sender=user)
    assert old.debt(user) == 0
    assert new.user_state(user) == [collateral + amount, 0, v1_debt, 10]
    assert token.balanceOf(user) == 0
    assert crvusd.balanceOf(user) == balance + in_bands
    assert token.balanceOf(zap.address) == crvusd.balanceOf(zap.address) == 0
    # V1 takes the whole debt from the zap, so no allowance is left.
    assert crvusd.allowance(zap.address, old.address) == 0
