import boa
import pytest
from eth_account import Account

from scripts.deploy.mint.blueprints import ROOT
from tests.utils.deployers import MINT_CONTROLLER_DEPLOYER, STABLECOIN_DEPLOYER

DEBT = 100 * 10**18


@pytest.fixture(scope="module")
def token():
    # The stablecoin code is the ERC20 with an EIP-2612 permit that the repository has.
    return STABLECOIN_DEPLOYER.deploy("Collateral", "COL")


@pytest.fixture(scope="module")
def add_market(mint_factory, admin, price_oracle, mint_monetary_policy):
    def create(collateral):
        controller, _ = mint_factory.add_market(
            collateral,
            100,
            10**6,
            0,
            price_oracle,
            mint_monetary_policy,
            10**17,
            7 * 10**16,
            10**24,
            sender=admin,
        )
        return MINT_CONTROLLER_DEPLOYER.at(controller)

    return create


@pytest.fixture(scope="module")
def source(add_market, token):
    # V2 stands in for V1 offline. Its repay-on-behalf requires an approval that V1 does not.
    return add_market(token)


@pytest.fixture(scope="module")
def zap(source, mint_factory):
    return boa.load(ROOT / "zaps/MigrationZapMint.vy", mint_factory.address)


@pytest.fixture(scope="module")
def destination(zap, add_market, token):
    return add_market(token)


@pytest.fixture(scope="module")
def account():
    return Account.create()


@pytest.fixture(scope="module")
def borrower(account, source, zap, token):
    """Holds a V1 loan and 2 spare tokens; has approved nothing to V2 or to the zap."""
    user = account.address
    boa.deal(token, user, 3 * 10**18)
    with boa.env.prank(user):
        token.approve(source, 10**18)
        source.create_loan(10**18, DEBT, 10)
        source.approve(zap, True)
    return user
