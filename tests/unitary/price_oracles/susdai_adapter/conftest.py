"""Fixtures for SUSDaiAdapter unit tests.

The adapter's only collaborator is Chainlink's SUSDAI / USDAI Exchange Rate
feed at a hardcoded address. A settable mock is deployed at that address, so
tests drive the answer and its update time directly instead of forking mainnet.
"""

import boa
import pytest

from tests.utils.deployers import SUSDAI_ADAPTER_DEPLOYER


FEED_ADDRESS = "0x0fBE44B96320EBD455FF9CCE0781fA9A83Ddee7a"
WAD = 10**18
MAX_AGE = 30 * 3600
MIN_ANSWER = 5 * 10**17
MAX_ANSWER = 2 * 10**18
# The feed's answer at Ethereum block 26,436,020 (17 November 2026).
PINNED_ANSWER = 1126419712779448167
# The feed's first answer (23 June 2026), 1e18 times too large.
MISSCALED_ANSWER = 1093092812275203105000000000000000000

FEED_DEPLOYER = boa.loads_partial("""
# pragma version 0.4.3
decimals: public(uint8)
answer: public(int256)
updated_at: public(uint256)
round_id: public(uint80)
fail: public(bool)

@deploy
def __init__():
    self.decimals = 18

@external
def set_answer(_answer: int256, _updated_at: uint256):
    self.round_id += 1
    self.answer = _answer
    self.updated_at = _updated_at

@external
def set_decimals(_decimals: uint8):
    self.decimals = _decimals

@external
def set_fail(_fail: bool):
    self.fail = _fail

@external
@view
def latestRoundData() -> (uint80, int256, uint256, uint256, uint80):
    assert not self.fail, "feed unavailable"
    # startedAt is 0, so an adapter that reads it instead of updatedAt goes stale.
    return self.round_id, self.answer, 0, self.updated_at, self.round_id
""")


@pytest.fixture
def feed():
    """Mock feed at the hardcoded address, answering the pinned mainnet rate now."""
    with boa.env.anchor():
        mock = FEED_DEPLOYER.deploy(override_address=FEED_ADDRESS)
        mock.set_answer(PINNED_ANSWER, boa.env.evm.patch.timestamp)
        yield mock


@pytest.fixture
def adapter(feed):
    return SUSDAI_ADAPTER_DEPLOYER.deploy()


@pytest.fixture
def post(feed):
    """Post a new answer, updated now."""

    def _post(answer):
        feed.set_answer(answer, boa.env.evm.patch.timestamp)

    return _post
