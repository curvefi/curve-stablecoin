# pragma version 0.4.3
"""
@title GaugeMock
@notice The staking and transfer functions of a Curve liquidity gauge that MigrationZapLend calls.
"""

from curve_std.interfaces import IERC20

lp_token: public(immutable(IERC20))
balanceOf: public(HashMap[address, uint256])
allowance: public(HashMap[address, HashMap[address, uint256]])


@deploy
def __init__(_lp_token: IERC20):
    lp_token = _lp_token


@external
def deposit(_value: uint256, _addr: address = msg.sender):
    self.balanceOf[_addr] += _value
    assert extcall lp_token.transferFrom(msg.sender, self, _value)


@external
def withdraw(_value: uint256):
    self.balanceOf[msg.sender] -= _value
    assert extcall lp_token.transfer(msg.sender, _value)


@external
def approve(_spender: address, _value: uint256) -> bool:
    self.allowance[msg.sender][_spender] = _value
    return True


@external
def transferFrom(_from: address, _to: address, _value: uint256) -> bool:
    self.allowance[_from][msg.sender] -= _value
    self.balanceOf[_from] -= _value
    self.balanceOf[_to] += _value
    return True
