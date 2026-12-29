import boa
import pytest

from scripts.deploy.mint.blueprints import ROOT
from tests.utils.deployers import ERC20_MOCK_DEPLOYER, MINT_CONTROLLER_DEPLOYER


@pytest.fixture(scope="module")
def token():
    return ERC20_MOCK_DEPLOYER.deploy(18)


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
    # V2 stands in for V1 offline. Its repay-on-behalf requires an extra approval.
    return add_market(token)


@pytest.fixture(scope="module")
def zap(source, mint_factory):
    return boa.load(ROOT / "zaps/MigrationZapMint.vy", mint_factory.address)


@pytest.fixture(scope="module")
def destination(zap, add_market, token):
    return add_market(token)


@pytest.fixture(scope="module")
def borrower(source, destination, zap, token):
    user = boa.env.generate_address("borrower")
    with boa.env.prank(user):
        boa.deal(token, user, 3 * 10**18)
        token.approve(source, 10**18)
        source.create_loan(10**18, 100 * 10**18, 10)
        source.approve(zap, True)
        destination.approve(zap, True)
        token.approve(zap, 10**18)
    return user
