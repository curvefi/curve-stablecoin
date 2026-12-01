import boa
import pytest

from tests.utils.deployers import USG_AGGREGATOR_ADAPTER_DEPLOYER


AGGREGATOR_ADDRESS = "0x970b2F2cEc66F92dE81DAe6af363d1D135dD2F97"
WAD = 10**18

AGGREGATOR_DEPLOYER = boa.loads_partial("""
# pragma version 0.4.3
value: public(uint256)
fail: public(bool)
writes: public(uint256)

@external
def set_value(_value: uint256):
    self.value = _value

@external
def set_fail(fail: bool):
    self.fail = fail

@external
@view
def price() -> uint256:
    assert not self.fail, "aggregator unavailable"
    return self.value

@external
def price_w() -> uint256:
    assert not self.fail, "aggregator unavailable"
    self.writes += 1
    return self.value
""")


@pytest.fixture
def aggregator():
    with boa.env.anchor():
        mock = AGGREGATOR_DEPLOYER.deploy(override_address=AGGREGATOR_ADDRESS)
        mock.set_value(WAD)
        yield mock


@pytest.fixture
def adapter(aggregator):
    return USG_AGGREGATOR_ADAPTER_DEPLOYER.deploy()
