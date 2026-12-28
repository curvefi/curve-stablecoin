# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title Shrink Zap
@author Curve.Finance
@license Copyright (c) Curve.Finance, 2020-2026 - all rights reserved
@notice Lets anyone shrink a soft-liquidated LlamaLend position whose health is low: its
        converted part repays debt and the remaining collateral is placed again below the
        active band, which brings health back to that of a new loan. If the converted part
        covers the whole debt, the loan is closed and the rest goes to the borrower.
        A borrower opts in by approving this contract in the controller and may set own params.
@dev The controller approval also covers borrowing and removing collateral, so this contract is
     immutable and its only call that changes a position is a repay of nothing but the converted
     part. It holds no tokens.
     Health is measured in widths of a band (1 / A): the price going through all bands of a
     position and back costs a few of them, whatever the number of bands. The threshold reads
     no discount of the market, so a change of the discounts does not move it.
     While the loan stays open, a shrink also has to raise what covers the debt, 1 + health,
     by one band: where a new loan has less health than the threshold, this is what keeps a
     position that lost nothing from a shrink. It follows the discounts of the market, as
     the health after a shrink does.
     Health moves with trades, with interest and with the oracle alone.
     The default threshold is what the last bands of a position cost. The controller shrinks
     only while 4 bands are left below the active one, and after that nothing can raise
     health until the converted part covers the debt. With the price at rest interest takes
     2.4 to 2.8 band widths of health on that way, at any rate and for 5 to 20 bands.
@custom:security security@curve.finance
@custom:kill No admin and nothing to kill. A borrower opts out by revoking the approval in the controller.
"""

from curve_stablecoin.interfaces import IController


event SetParams:
    user: indexed(address)
    health_bands: uint256


struct Params:
    health_bands: uint256  # health, in band widths, from which a shrink is allowed
    is_set: bool


WAD: constant(int256) = 10**18
DEFAULT_HEALTH_BANDS: constant(uint256) = 25 * 10**17
_params: HashMap[address, Params]


@internal
@view
def _params_of(_user: address) -> Params:
    params: Params = self._params[_user]
    if params.is_set:
        return params
    return Params(health_bands=DEFAULT_HEALTH_BANDS, is_set=False)


@external
@view
def params(_user: address) -> Params:
    """
    @notice Condition under which positions of `_user` may be shrunk: own if set, else default
    @param _user Borrower
    @return Threshold as in `set_params`, and whether the borrower has set it
    """
    return self._params_of(_user)


@external
def set_params(_health_bands: uint256):
    """
    @notice Set the condition under which the caller's positions may be shrunk
    @param _health_bands Health, in band widths and 1e18-based, at or below which a shrink is
                         allowed: health * A <= _health_bands. 0 allows it only at a health
                         of zero or below
    """
    self._params[msg.sender] = Params(health_bands=_health_bands, is_set=True)
    log SetParams(user=msg.sender, health_bands=_health_bands)


@internal
@view
def _shrink_allowed(_controller: IController, _user: address) -> bool:
    # The health that hard liquidation reads
    health: int256 = staticcall _controller.health(_user, True)
    state: uint256[4] = staticcall _controller.user_state(_user)
    A: uint256 = staticcall (staticcall _controller.amm()).A()
    if state[1] < state[2]:
        # The loan stays open, so the shrink has to help. The new position gets a price term
        # for the distance from the oracle to its bands, which is gone when the price
        # reaches them, so it is left out: a soft-liquidated position has none.
        # The shrink stores the market's liquidation discount for the user and the preview
        # is under it, so a raise of that discount counts against the shrink.
        after: int256 = staticcall _controller.repay_health_preview(0, 0, _user, True, False)
        # A new placement is rounded down to a whole band, which alone raises what covers
        # the debt, 1 + health, by up to one band, a factor of A / (A - 1). A smaller raise
        # is rounding and not help.
        if (after - health) * convert(A - 1, int256) < WAD + health:
            return False
    if health <= 0:
        return True
    return convert(health, uint256) * A <= self._params_of(_user).health_bands


@external
@view
def shrink_allowed(_controller: IController, _user: address) -> bool:
    """
    @notice Whether the position of `_user` meets the conditions for a shrink.
            Reverts when the controller would refuse one: nothing is converted, fewer than
            4 bands are left below the active one, or the debt left is too high for the
            collateral left. `shrink` also needs the borrower's approval of this contract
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
