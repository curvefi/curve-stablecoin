# pragma version 0.4.3
"""
@title Capped USG Aggregator Adapter
@author Curve.Finance
@license Copyright (c) Curve.Finance, 2020-2026 - all rights reserved
@notice Exposes Tangent's USG price aggregator as an IPriceOracle, capped at
        1 dollar per USG. Prices are 1e18-scaled.
@dev Ethereum Mainnet only: the aggregator address is hardcoded.
     The aggregator is a copy of Curve's crvUSD price aggregator
     (AggregatorStablePriceV3) over USG's Curve pools, with the minimum pool
     size lowered to 20,000 LP tokens. It weights the pools' EMA prices by
     an average of their LP supply and counts the coin USG is paired with
     (USDC, frxUSD) as one dollar. If no pool reaches the minimum size it
     returns 1, so USG is then valued at $1 even during a depeg. Its admin,
     Tangent's multisig, can add and remove pools.
     This adapter adds no EMA; upstream call failures propagate to the caller.
@custom:security security@curve.finance
@custom:kill There is no need to kill this contract, just kill the underlying market
"""

from curve_stablecoin.interfaces import IPriceOracle
from curve_stablecoin import constants as c

implements: IPriceOracle

USG_AGGREGATOR: public(constant(IPriceOracle)) = IPriceOracle(0x970b2F2cEc66F92dE81DAe6af363d1D135dD2F97)
WAD: constant(uint256) = c.WAD


@external
@view
def price() -> uint256:
    """@notice Capped dollars per USG, scaled to 1e18."""
    return min(WAD, staticcall USG_AGGREGATOR.price())


@external
def price_w() -> uint256:
    """@notice Capped dollars per USG; the aggregator stores this block's price and supply averages."""
    return min(WAD, extcall USG_AGGREGATOR.price_w())
