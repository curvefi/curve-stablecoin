# pragma version 0.4.3

"""
This contract is for testing only.
If you see it on mainnet - it won't be used for anything except testing the actual deployment

A market as ShrinkZap reads it, with every value set by the test: a controller and its AMM
in one contract. It reaches the states a real market does not give at will, such as a
shrink that lowers health.
"""

A: public(uint256)

_health: int256
_health_after: int256
_borrowed: uint256
_debt: uint256


@external
def set_state(
    _health: int256, _health_after: int256, _borrowed: uint256, _debt: uint256, _A: uint256
):
    self._health = _health
    self._health_after = _health_after
    self._borrowed = _borrowed
    self._debt = _debt
    self.A = _A


@external
@view
def amm() -> address:
    return self


@external
@view
def health(_user: address, _full: bool) -> int256:
    assert _full
    return self._health


@external
@view
def user_state(_user: address) -> uint256[4]:
    return [0, self._borrowed, self._debt, 0]


@external
@view
def repay_health_preview(
    _d_collateral: uint256, _d_debt: uint256, _for: address, _shrink: bool, _full: bool
) -> int256:
    assert _d_collateral == 0 and _d_debt == 0 and _shrink and not _full
    return self._health_after
