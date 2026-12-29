"""Rehearse DAO activation and migrate real V1 positions created on an Ethereum fork."""

import boa
import pytest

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

V1 = """
@external
def create_loan(collateral: uint256, debt: uint256, bands: uint256): ...
"""
TOKEN = """
@external
def approve(spender: address, amount: uint256) -> bool: ...
@external
@view
def balanceOf(user: address) -> uint256: ...
"""


@pytest.fixture(scope="module")
def factory():
    with boa.fork(WEB3_PROVIDER_URL, block_identifier=26_699_536, allow_dirty=True):
        yield boa.load_vyi(ROOT / "interfaces/IControllerFactory.vyi").at(FACTORY)


@pytest.fixture(scope="module")
def contracts(factory):
    return deploy()


@pytest.mark.parametrize(
    "index, amount",
    [(1, 10**18), (2, 10**8), (3, 10**18)],
    ids=["wstETH", "WBTC", "WETH"],
)
def test_migrate(factory, contracts, index, amount):
    proxy = boa.loads_vyi(PROXY_ABI).at(PROXY)
    controllers = boa.load_vyi(ROOT / "interfaces/IController.vyi")
    old = controllers.at(factory.controllers(index))
    amm = boa.load_vyi(ROOT / "interfaces/IAMM.vyi").at(factory.amms(index))
    token = boa.loads_vyi(TOKEN).at(factory.collaterals(index))
    market = Market(
        token.address,
        amm.A(),
        amm.fee(),
        amm.price_oracle_contract(),
        old.monetary_policy(),
        old.loan_discount(),
        old.liquidation_discount(),
        10**24,
    )
    calls = rehearse(factory, proxy, contracts, [market])
    assert len(calls) == 2
    new = controllers.at(factory.controllers(contracts["first_v2"]))
    zap = boa.load_partial(ROOT / "zaps/MigrationZapMint.vy").at(contracts["zap"])
    user = boa.env.generate_address("borrower")
    debt = 100 * 10**18
    boa.deal(token, user, amount, adjust_supply=False)
    token.approve(old.address, amount, sender=user)
    boa.loads_vyi(V1).at(old.address).create_loan(amount, debt, 10, sender=user)
    factory.set_debt_ceiling(old.address, 0, sender=factory.admin())
    new.approve(zap.address, True, sender=user)
    token.approve(zap.address, amount, sender=user)
    zap.migrate(index, contracts["first_v2"], 10, debt, 0, sender=user)
    assert old.debt(user) == 0
    assert new.user_state(user) == [amount, 0, debt, 10]
    assert token.balanceOf(zap.address) == token.balanceOf(user) == 0
    assert boa.loads_vyi(TOKEN).at(factory.stablecoin()).balanceOf(zap.address) == 0
