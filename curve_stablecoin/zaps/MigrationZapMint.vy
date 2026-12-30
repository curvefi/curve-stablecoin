# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title crvUSD Mint V1 to V2 Migration Zap
@author Curve Finance
@license Copyright (c) Curve Finance, 2026 - all rights reserved
@notice Refinance a collateral-only V1 position using the V2 deposit callback.
@custom:security Trusts factory registrations, standard non-rebasing ERC20 collateral and
                 V2 callback semantics. Deploy before the first V2 registration.
@custom:kill No admin. Users can revoke controller and token approvals and exit directly.
"""

from curve_std.interfaces import IERC20
from curve_stablecoin.interfaces import IController
from curve_stablecoin.interfaces import IControllerFactory


interface LegacyController:
    def repay(_amount: uint256, _user: address): nonpayable


interface EthController:
    def repay(_amount: uint256, _user: address, _max_band: int256, _use_eth: bool): nonpayable


event Migrate:
    user: indexed(address)
    source: indexed(address)
    destination: indexed(address)
    collateral: uint256
    debt: uint256


FACTORY: public(immutable(IControllerFactory))
FIRST_V2: public(immutable(uint256))
CRVUSD: immutable(IERC20)
WETH: immutable(address)

# Only the controller called by migrate may consume this callback, once.
expected_callback: transient(bytes32)


@deploy
def __init__(_factory: IControllerFactory):
    FACTORY = _factory
    FIRST_V2 = staticcall _factory.n_collaterals()
    assert FIRST_V2 > 0, "No V1 markets"
    CRVUSD = staticcall _factory.stablecoin()
    WETH = staticcall _factory.WETH()


@external
def migrate(
    _from_id: uint256, _to_id: uint256, _bands: uint256, _max_debt: uint256, _min_health: uint256
):
    """
    @notice Move the caller's entire debt and returned collateral. Approve the zap on
            the V2 controller and on the collateral token before calling.
    @param _from_id Global factory index of the V1 market
    @param _to_id Global factory index of the V2 market
    @param _bands Number of bands in the new loan
    @param _max_debt Maximum debt including accrued interest, in crvUSD wei
    @param _min_health Minimum resulting health(true), scaled by 1e18
    """
    assert _from_id < FIRST_V2 and _to_id >= FIRST_V2, "Wrong direction"
    source: address = staticcall FACTORY.controllers(_from_id)
    destination: IController = IController(staticcall FACTORY.controllers(_to_id))
    token: address = staticcall FACTORY.collaterals(_from_id)
    assert token == staticcall FACTORY.collaterals(_to_id), "Wrong collateral"
    state: uint256[4] = staticcall IController(source).user_state(msg.sender)
    assert state[1] == 0, "In liquidation"
    debt: uint256 = state[2]
    assert debt > 0 and debt <= _max_debt, "Invalid debt"

    data: Bytes[64] = abi_encode(source, token)
    self.expected_callback = keccak256(abi_encode(destination.address, msg.sender, debt, data))
    extcall destination.create_loan(0, debt, _bands, msg.sender, self, data)
    assert self.expected_callback == empty(bytes32), "Missing callback"
    assert staticcall destination.health(msg.sender, True) >= convert(
        _min_health, int256
    ), "Low health"


@external
@reentrant
def callback_deposit(
    _user: address,
    _borrowed: uint256,
    _collateral: uint256,
    _debt: uint256,
    _data: Bytes[64],
) -> uint256[2]:
    """
    @notice Use V2 proceeds to close V1. The unlocked collateral goes to the user first.
    @return Zero crvUSD and the collateral to deposit on behalf of the user
    """
    callback: bytes32 = keccak256(abi_encode(msg.sender, _user, _debt, _data))
    assert callback == self.expected_callback, "Unexpected callback"
    self.expected_callback = empty(bytes32)
    source: address = empty(address)
    token: IERC20 = empty(IERC20)
    source, token = abi_decode(_data, (address, IERC20))

    before: uint256 = staticcall token.balanceOf(_user)
    assert extcall CRVUSD.approve(source, _debt)
    if token.address == WETH:
        # V1 defaults to native ETH. Keep it wrapped for the V2 AMM.
        extcall EthController(source).repay(_debt, _user, max_value(int256), False)
    else:
        extcall LegacyController(source).repay(_debt, _user)
    assert staticcall IController(source).debt(_user) == 0, "V1 debt remains"

    released: uint256 = staticcall token.balanceOf(_user) - before
    assert released > 0, "No collateral"
    assert extcall token.transferFrom(_user, self, released, default_return_value=True)
    assert extcall token.approve(msg.sender, released, default_return_value=True)
    log Migrate(user=_user, source=source, destination=msg.sender, collateral=released, debt=_debt)
    return [0, released]
