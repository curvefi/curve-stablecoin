# pragma version 0.4.3
"""
@title sUSDai Adapter
@author Curve.Finance
@license Copyright (c) Curve.Finance, 2020-2026 - all rights reserved
@notice Exposes sUSDai's exchange rate as an ERC4626-style `convertToAssets`,
        read from Chainlink's SUSDAI / USDAI Exchange Rate feed.
@dev Ethereum Mainnet only: the feed address is hardcoded. sUSDai on Ethereum is
     a bridged share of the Arbitrum vault and has no `convertToAssets` of its
     own; the feed posts the vault's rate every 24 hours or on a 0.5% move.

     Calls revert when the feed's answer is older than MAX_AGE or outside
     [MIN_ANSWER, MAX_ANSWER]. The range rejects a mis-scaled answer: the feed's
     first answers (23 June 2026) were 1e18 times too large. Below MIN_ANSWER the
     market stops pricing instead of liquidating at a wrong price.

     The result is in USDai, 18 decimals like sUSDai, so `convertToAssets(1e18)`
     is a 1e18-scaled price, as `ERC4626EMAOracle` requires. The feed's decimals
     are checked once, at deployment; if Chainlink repoints the proxy at an
     aggregator with another scale, the range check is what rejects it. Upstream
     call failures propagate to the caller.
@custom:security security@curve.finance
@custom:kill There is no need to kill this contract, just kill the underlying market
"""

from curve_stablecoin import constants as c

interface AggregatorV3:
    def decimals() -> uint8: view
    def latestRoundData() -> (uint80, int256, uint256, uint256, uint80): view


FEED: public(constant(AggregatorV3)) = AggregatorV3(0x0fBE44B96320EBD455FF9CCE0781fA9A83Ddee7a)
# The feed's heartbeat is 24 hours; six hours of slack.
MAX_AGE: public(constant(uint256)) = 30 * 3600
MIN_ANSWER: public(constant(int256)) = 5 * 10**17
MAX_ANSWER: public(constant(int256)) = 2 * 10**18
WAD: constant(uint256) = c.WAD


@deploy
def __init__():
    assert staticcall FEED.decimals() == 18  # dev: unexpected feed decimals


@internal
@view
def _rate() -> uint256:
    round_id: uint80 = 0
    answer: int256 = 0
    started_at: uint256 = 0
    updated_at: uint256 = 0
    answered_in_round: uint80 = 0
    round_id, answer, started_at, updated_at, answered_in_round = staticcall FEED.latestRoundData()
    assert updated_at + MAX_AGE >= block.timestamp  # dev: stale rate
    assert answer >= MIN_ANSWER and answer <= MAX_ANSWER  # dev: rate out of range
    return convert(answer, uint256)


@external
@view
def convertToAssets(_shares: uint256) -> uint256:
    """
    @notice Returns the USDai value of `_shares` sUSDai at the feed's exchange rate.
    @param _shares Amount of sUSDai, 18 decimals
    @return Amount of USDai, 18 decimals
    """
    return _shares * self._rate() // WAD
