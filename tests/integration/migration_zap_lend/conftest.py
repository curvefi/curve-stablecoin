import boa
import pytest
from eth_account import Account

from tests.utils.deployers import (
    ERC20_MOCK_DEPLOYER,
    GAUGE_FACTORY_MOCK_DEPLOYER,
    GAUGE_MOCK_DEPLOYER,
    LEGACY_LEND_FACTORY_MOCK_DEPLOYER,
    MIGRATION_ZAP_LEND_DEPLOYER,
    STABLECOIN_DEPLOYER,
)

SEED = 1000 * 10**18
DEBT = 100 * 10**18


@pytest.fixture(scope="module")
def token():
    # The stablecoin code is the ERC20 with an EIP-2612 permit that the repository has.
    return STABLECOIN_DEPLOYER.deploy("Collateral", "COL")


@pytest.fixture(scope="module")
def asset():
    return ERC20_MOCK_DEPLOYER.deploy(18)


@pytest.fixture(scope="module")
def add_market(proto, configurator, admin, price_oracle):
    def create(collateral, borrowed, seed=SEED):
        market = proto.create_lending_market(
            borrowed_token=borrowed,
            collateral_token=collateral,
            A=100,
            fee=10**16,
            loan_discount=9 * 10**16,
            liquidation_discount=6 * 10**16,
            price_oracle=price_oracle,
            min_borrow_rate=10**15 // (365 * 86400),
            max_borrow_rate=10**18 // (365 * 86400),
            seed_amount=seed,
        )
        configurator.set_borrow_cap(market["controller"], SEED, sender=admin)
        return market

    return create


@pytest.fixture(scope="module")
def legacy_factory():
    return LEGACY_LEND_FACTORY_MOCK_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def gauge_factory():
    return GAUGE_FACTORY_MOCK_DEPLOYER.deploy()


@pytest.fixture(scope="module")
def register(legacy_factory):
    def add(market, collateral, borrowed):
        market["gauge"] = GAUGE_MOCK_DEPLOYER.deploy(market["vault"])
        legacy_factory.add_market(
            market["controller"], market["vault"], market["gauge"], borrowed, collateral
        )
        return market

    return add


@pytest.fixture(scope="module")
def source(add_market, register, token, asset):
    # V2 stands in for V1 offline. Its repay-on-behalf requires an approval that V1 does not.
    return register(add_market(token, asset), token, asset)


@pytest.fixture(scope="module")
def destination(source, add_market, gauge_factory, token, asset):
    market = add_market(token, asset)
    market["gauge"] = GAUGE_MOCK_DEPLOYER.deploy(market["vault"])
    gauge_factory.set_gauge(market["vault"], market["gauge"])
    return market


@pytest.fixture(scope="module")
def zap(source, legacy_factory, factory, gauge_factory):
    return MIGRATION_ZAP_LEND_DEPLOYER.deploy(legacy_factory, factory, gauge_factory)


@pytest.fixture(scope="module")
def account():
    return Account.create()


@pytest.fixture(scope="module")
def borrower(account, source, zap, token):
    """Holds a V1 loan and 2 spare tokens; has approved nothing to V2 or to the zap."""
    user = account.address
    boa.deal(token, user, 3 * 10**18)
    with boa.env.prank(user):
        token.approve(source["controller"], 10**18)
        source["controller"].create_loan(10**18, DEBT, 10)
        source["controller"].approve(zap, True)
    return user


@pytest.fixture(scope="module")
def lender(source, zap, asset):
    """Holds V1 vault shares approved to the zap."""
    user = boa.env.generate_address("lender")
    with boa.env.prank(user):
        boa.deal(asset, user, 500 * 10**18)
        asset.approve(source["vault"], 500 * 10**18)
        source["vault"].deposit(500 * 10**18)
        source["vault"].approve(zap, 2**256 - 1)
    return user
