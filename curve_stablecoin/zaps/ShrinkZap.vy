# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title Shrink Zap
@author Curve.Finance
@license Copyright (c) Curve.Finance, 2020-2026 - all rights reserved
@notice Lets anyone shrink a soft-liquidated LlamaLend position that has lost enough health:
        its converted part repays debt and the remaining collateral is placed again below the
        active band, which brings health back to that of a fresh loan. If the converted part
        covers the whole debt, the loan is closed and the rest goes to the borrower.
        A borrower opts in by approving this contract in the controller and may set own params.
@dev The controller approval also covers borrowing and removing collateral, so this contract is
     immutable and its only call that changes a position is a repay of nothing but the converted
     part. It holds no tokens.
     Health and the converted part move only with trades against the borrower's own liquidity at
     the AMM's oracle-driven prices, so pushing a position across the conditions costs the pusher.
@custom:security security@curve.finance
@custom:kill No admin and nothing to kill. A borrower opts out by revoking the approval in the controller.
"""

from curve_stablecoin.interfaces import IController

from curve_stablecoin import constants as c


event SetParams:
    user: indexed(address)
    health_lost: uint256
    min_budget_used: uint256
    max_budget_used: uint256


struct Params:
    health_lost: uint256  # share of fresh health lost from which a shrink is allowed
    min_budget_used: uint256  # share of the budget under which a shrink is never allowed
    max_budget_used: uint256  # share of the budget from which a shrink is allowed anyway
    is_set: bool


# https://github.com/vyperlang/vyper/issues/4723
WAD: constant(uint256) = c.WAD

DEFAULT_HEALTH_LOST: constant(uint256) = 30 * 10**16
DEFAULT_MIN_BUDGET_USED: constant(uint256) = 25 * 10**16
DEFAULT_MAX_BUDGET_USED: constant(uint256) = 90 * 10**16
_params: HashMap[address, Params]


@internal
@view
def _params_of(_user: address) -> Params:
    params: Params = self._params[_user]
    if params.is_set:
        return params
    return Params(
        health_lost=DEFAULT_HEALTH_LOST,
        min_budget_used=DEFAULT_MIN_BUDGET_USED,
        max_budget_used=DEFAULT_MAX_BUDGET_USED,
        is_set=False,
    )


@external
@view
def params(_user: address) -> Params:
    """
    @notice Conditions under which positions of `_user` may be shrunk: own if set, else default
    @param _user Borrower
    @return Shares as in `set_params`, and whether the borrower has set them
    """
    return self._params_of(_user)


@external
def set_params(_health_lost: uint256, _min_budget_used: uint256, _max_budget_used: uint256):
    """
    @notice Set the conditions under which the caller's positions may be shrunk.
            Health lost is measured against a fresh loan; the budget is the loss which the
            converted part of the position can still cover. All values are 1e18-based shares.
    @param _health_lost Share of fresh health lost from which a shrink is allowed.
                        1e18 leaves only `_max_budget_used` to allow it
    @param _min_budget_used Share of the budget under which a shrink is never allowed.
                            0 turns this check off
    @param _max_budget_used Share of the budget from which a shrink is allowed whatever
                            the health lost. 1e18 is the point where a shrink stops being possible
    """
    assert _health_lost <= WAD, "health_lost above 1"
    assert _min_budget_used <= _max_budget_used, "min above max"
    assert _max_budget_used <= WAD, "max_budget_used above 1"
    self._params[msg.sender] = Params(
        health_lost=_health_lost,
        min_budget_used=_min_budget_used,
        max_budget_used=_max_budget_used,
        is_set=True,
    )
    log SetParams(
        user=msg.sender,
        health_lost=_health_lost,
        min_budget_used=_min_budget_used,
        max_budget_used=_max_budget_used,
    )


@internal
@view
def _shrink_allowed(_controller: IController, _user: address) -> bool:
    state: uint256[4] = staticcall _controller.user_state(_user)
    borrowed: uint256 = state[1]
    debt: uint256 = state[2]
    if borrowed == 0:
        return False  # nothing is converted, so there is nothing to repay with

    discount: uint256 = (
        staticcall _controller.loan_discount() + staticcall _controller.extra_health(_user)
    )
    # 1 + health right after the controller places a position: where a shrink brings it back
    fresh: uint256 = (WAD - staticcall _controller.liquidation_discount()) * WAD // (WAD - discount)
    loss: int256 = convert(fresh - WAD, int256) - staticcall _controller.health(_user, False)
    # Loss up to which the controller accepts a shrink: each repaid unit frees `discount` of margin
    budget: uint256 = fresh * discount * borrowed // (WAD * debt)

    params: Params = self._params_of(_user)
    return loss >= convert(params.min_budget_used * budget // WAD, int256) and (
        loss >= convert(params.health_lost * (fresh - WAD) // WAD, int256)
        or loss >= convert(params.max_budget_used * budget // WAD, int256)
    )


@external
@view
def shrink_allowed(_controller: IController, _user: address) -> bool:
    """
    @notice Whether the position of `_user` meets the conditions for a shrink.
            The controller can still refuse it: the borrower has not approved this contract,
            fewer than 4 bands are left below the active one, or the loss exceeds the budget
    @param _controller Controller of the market
    @param _user Borrower
    @return True if `shrink` would pass this contract's own check
    """
    return self._shrink_allowed(_controller, _user)


@external
def shrink(_controller: IController, _user: address):
    """
    @notice Repay debt of `_user` with the converted part of the position and place the rest
            of the collateral below the active band. If the converted part covers the whole
            debt, the loan is closed and what is left of both tokens goes to `_user`
    @param _controller Controller of the market
    @param _user Borrower who has approved this contract in the controller
    """
    assert self._shrink_allowed(_controller, _user), "Not allowed"
    extcall _controller.repay(0, _user, max_value(int256), empty(address), b"", True)
