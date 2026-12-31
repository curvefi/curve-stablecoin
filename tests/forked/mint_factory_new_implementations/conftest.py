import boa
import pytest

from scripts.deploy.mint.blueprints import ROOT, mint_deployer
from scripts.deploy.mint.deploy import FACTORY
from tests.forked.settings import WEB3_PROVIDER_URL
from tests.utils.deployers import (
    AMM_DEPLOYER,
    CONFIGURATOR_DEPLOYER,
    CONSTANT_MONETARY_POLICY_DEPLOYER,
    CONTROLLER_VIEW_DEPLOYER,
    DUMMY_PRICE_ORACLE_DEPLOYER,
    ERC20_MOCK_DEPLOYER,
)


@pytest.fixture(scope="module", autouse=True)
def boa_fork():
    assert WEB3_PROVIDER_URL is not None, (
        "Provider url is not set, add WEB3_PROVIDER_URL param to env"
    )
    with boa.fork(WEB3_PROVIDER_URL, allow_dirty=True):
        yield


@pytest.fixture(scope="module")
def mint_factory():
    return boa.load_vyi(ROOT / "interfaces/IControllerFactory.vyi").at(FACTORY)


@pytest.fixture(scope="module")
def admin(mint_factory):
    return mint_factory.admin()


@pytest.fixture(scope="module")
def configurator(admin):
    return CONFIGURATOR_DEPLOYER.deploy(admin)


@pytest.fixture(scope="module")
def controller_blueprint(configurator):
    view = CONTROLLER_VIEW_DEPLOYER.deploy_as_blueprint()
    return mint_deployer(view.address, configurator.address).deploy_as_blueprint()


@pytest.fixture(scope="module")
def amm_blueprint():
    return AMM_DEPLOYER.deploy_as_blueprint()


@pytest.fixture(scope="module")
def collateral_token():
    return ERC20_MOCK_DEPLOYER.deploy(18)


@pytest.fixture(scope="module")
def crvusd(mint_factory):
    return boa.load_partial(ROOT / "Stablecoin.vy").at(mint_factory.stablecoin())


@pytest.fixture(scope="module")
def price_oracle(admin):
    return DUMMY_PRICE_ORACLE_DEPLOYER.deploy(admin, 100 * 10**18, sender=admin)


@pytest.fixture(scope="module")
def monetary_policy(admin):
    return CONSTANT_MONETARY_POLICY_DEPLOYER.deploy(admin, sender=admin)
