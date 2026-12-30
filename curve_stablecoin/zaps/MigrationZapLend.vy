# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title LlamaLend V1 to V2 Migration Zap
@author Curve Finance
@license Copyright (c) Curve Finance, 2026 - all rights reserved
@notice Refinance a collateral-only V1 loan using the V2 deposit callback, or move
        vault shares from a V1 vault to a V2 vault.
@custom:security Trusts the controller and vault code of both factories and V2 callback
                 semantics. Markets are permissionless, so tokens are not trusted: the zap
                 acts only for msg.sender and keeps no balance or allowance between calls.
                 Tokens must transfer exact amounts.
@custom:kill No admin. Users can revoke controller, vault share and token approvals and exit directly.
"""

from curve_std.interfaces import IERC20
from curve_stablecoin.interfaces import IController
from curve_stablecoin.interfaces import ILendFactory


interface LegacyFactory:
    def controllers(_id: uint256) -> address: view
    def vaults(_id: uint256) -> address: view
    def borrowed_tokens(_id: uint256) -> address: view
    def collateral_tokens(_id: uint256) -> address: view


interface LegacyController:
    def repay(_amount: uint256, _user: address): nonpayable


interface LegacyVault:
    def redeem(_shares: uint256, _receiver: address, _owner: address) -> uint256: nonpayable


event Migrate:
    user: indexed(address)
    source: indexed(address)
    destination: indexed(address)
    collateral: uint256
    debt: uint256


event MigrateShares:
    user: indexed(address)
    source: indexed(address)
    destination: indexed(address)
    assets: uint256
    shares: uint256


LEGACY_FACTORY: public(immutable(LegacyFactory))
FACTORY: public(immutable(ILendFactory))

# Only the controller called by migrate may consume this callback, once.
expected_callback: transient(bytes32)


@deploy
def __init__(_legacy_factory: LegacyFactory, _factory: ILendFactory):
    # The V2 factory has no such getter, so this also catches swapped arguments.
    assert staticcall _legacy_factory.controllers(0) != empty(address), "No V1 markets"
    LEGACY_FACTORY = _legacy_factory
    FACTORY = _factory


@external
def migrate(
    _from_id: uint256, _to_id: uint256, _bands: uint256, _max_debt: uint256, _min_health: uint256
):
    """
    @notice Move the caller's entire debt and returned collateral. Approve the zap on
            the V2 controller and on the collateral token before calling.
    @param _from_id V1 factory index of the market
    @param _to_id V2 factory index of the market
    @param _bands Number of bands in the new loan
    @param _max_debt Maximum debt including accrued interest, in borrowed token units
    @param _min_health Minimum resulting health(true), scaled by 1e18
    """
    source: address = staticcall LEGACY_FACTORY.controllers(_from_id)
    market: ILendFactory.Market = staticcall FACTORY.markets(_to_id)
    assert market.collateral_token.address == staticcall LEGACY_FACTORY.collateral_tokens(
        _from_id
    ), "Wrong collateral"
    assert market.borrowed_token.address == staticcall LEGACY_FACTORY.borrowed_tokens(
        _from_id
    ), "Wrong borrowed"
    state: uint256[4] = staticcall IController(source).user_state(msg.sender)
    assert state[1] == 0, "In liquidation"
    debt: uint256 = state[2]
    assert debt > 0 and debt <= _max_debt, "Invalid debt"

    destination: IController = market.controller
    data: Bytes[96] = abi_encode(source, market.borrowed_token, market.collateral_token)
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
    _data: Bytes[96],
) -> uint256[2]:
    """
    @notice Use V2 proceeds to close V1. The unlocked collateral goes to the user first.
    @return Zero borrowed tokens and the collateral to deposit on behalf of the user
    """
    callback: bytes32 = keccak256(abi_encode(msg.sender, _user, _debt, _data))
    assert callback == self.expected_callback, "Unexpected callback"
    self.expected_callback = empty(bytes32)
    source: address = empty(address)
    borrowed_token: IERC20 = empty(IERC20)
    collateral_token: IERC20 = empty(IERC20)
    source, borrowed_token, collateral_token = abi_decode(_data, (address, IERC20, IERC20))

    before: uint256 = staticcall collateral_token.balanceOf(_user)
    assert extcall borrowed_token.approve(source, _debt, default_return_value=True)
    extcall LegacyController(source).repay(_debt, _user)
    assert staticcall IController(source).debt(_user) == 0, "V1 debt remains"

    released: uint256 = staticcall collateral_token.balanceOf(_user) - before
    assert released > 0, "No collateral"
    assert extcall collateral_token.transferFrom(_user, self, released, default_return_value=True)
    assert extcall collateral_token.approve(msg.sender, released, default_return_value=True)
    log Migrate(user=_user, source=source, destination=msg.sender, collateral=released, debt=_debt)
    return [0, released]


@external
def migrate_shares(
    _from_id: uint256, _to_id: uint256, _shares: uint256, _min_shares: uint256
) -> uint256:
    """
    @notice Redeem the caller's V1 vault shares and deposit the assets in a V2 vault.
            Approve the zap on the V1 vault shares before calling.
    @param _from_id V1 factory index of the market
    @param _to_id V2 factory index of the market
    @param _shares V1 vault shares to redeem
    @param _min_shares Minimum V2 vault shares to receive
    @return V2 vault shares minted to the caller
    """
    source: address = staticcall LEGACY_FACTORY.vaults(_from_id)
    market: ILendFactory.Market = staticcall FACTORY.markets(_to_id)
    asset: IERC20 = market.borrowed_token
    assert asset.address == staticcall LEGACY_FACTORY.borrowed_tokens(_from_id), "Wrong asset"

    assets: uint256 = extcall LegacyVault(source).redeem(_shares, self, msg.sender)
    assert extcall asset.approve(market.vault.address, assets, default_return_value=True)
    shares: uint256 = extcall market.vault.deposit(assets, msg.sender)
    assert shares >= _min_shares, "Slippage"
    log MigrateShares(
        user=msg.sender,
        source=source,
        destination=market.vault.address,
        assets=assets,
        shares=shares,
    )
    return shares
