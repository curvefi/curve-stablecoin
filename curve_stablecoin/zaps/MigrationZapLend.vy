# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title LlamaLend V1 to V2 Migration Zap
@author Curve Finance
@license Copyright (c) Curve Finance, 2026 - all rights reserved
@notice Deposit callback of a V2 loan that repays the V1 loan of the same borrower, and
        a move of lender shares from a V1 vault or its gauge to a V2 vault or its gauge.
        A borrower calls V2 `create_loan(collateral, debt, N, borrower, zap, data)`, where
        data is an ABI-encoded `Migration`. V1 returns the collateral to the borrower's
        wallet and V2 takes `collateral` from the wallet of its caller.
@custom:security Borrowers approve nothing to the zap. Lenders approve the V1 vault shares or
                 the V1 gauge tokens they move. Trusts the controller, vault and gauge code
                 of the three factories and V2 callback semantics. Markets are
                 permissionless, so tokens are not trusted: the zap acts only for the
                 borrower named by a V2 controller or for msg.sender and keeps no balance
                 between calls. Tokens must transfer exact amounts.
@custom:kill No admin. Lenders can revoke the vault share and gauge token approvals. Users exit
             V1 and V2 directly.
"""

from curve_std.interfaces import IERC20
from curve_stablecoin.interfaces import IController
from curve_stablecoin.interfaces import ILendFactory


interface LegacyFactory:
    def controllers(_id: uint256) -> address: view
    def vaults(_id: uint256) -> address: view
    def gauges(_id: uint256) -> address: view
    def borrowed_tokens(_id: uint256) -> address: view
    def collateral_tokens(_id: uint256) -> address: view


interface LegacyController:
    def repay(_amount: uint256, _user: address): nonpayable


interface LegacyVault:
    def redeem(_shares: uint256, _receiver: address, _owner: address) -> uint256: nonpayable


interface LegacyGauge:
    def withdraw(_value: uint256): nonpayable


interface GaugeFactory:
    def get_gauge_from_lp_token(_lp_token: address) -> address: view


interface Gauge:
    def deposit(_value: uint256, _addr: address): nonpayable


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


# EIP-2612 signature of the user. A zero deadline means none.
struct Permit:
    deadline: uint256
    v: uint8
    r: bytes32
    s: bytes32


struct Migration:
    from_id: uint256  # V1 factory index of the market
    to_id: uint256  # V2 factory index of the market
    min_price: uint256  # Minimum price_oracle() of the V2 AMM
    permit: Permit  # For the V2 controller on the collateral token


LEGACY_FACTORY: public(immutable(LegacyFactory))
FACTORY: public(immutable(ILendFactory))
GAUGE_FACTORY: public(immutable(GaugeFactory))


@deploy
def __init__(_legacy_factory: LegacyFactory, _factory: ILendFactory, _gauge_factory: GaugeFactory):
    # The V2 factory has no such getter, so this also catches swapped arguments.
    assert staticcall _legacy_factory.controllers(0) != empty(address), "No V1 markets"
    LEGACY_FACTORY = _legacy_factory
    FACTORY = _factory
    GAUGE_FACTORY = _gauge_factory


@internal
def _permit(_token: address, _owner: address, _spender: address, _value: uint256, _permit: Permit):
    if _permit.deadline == 0:
        return
    if not raw_call(
        _token,
        abi_encode(
            _owner,
            _spender,
            _value,
            _permit.deadline,
            _permit.v,
            _permit.r,
            _permit.s,
            method_id=method_id("permit(address,address,uint256,uint256,uint8,bytes32,bytes32)"),
        ),
        revert_on_failure=False,
    ):
        # Anyone can submit a signature seen in the mempool first, and then it fails here.
        assert staticcall IERC20(_token).allowance(_owner, _spender) >= _value, "Permit failed"


@external
def callback_deposit(
    _user: address,
    _borrowed: uint256,
    _collateral: uint256,
    _debt: uint256,
    _data: Bytes[224],
) -> uint256[2]:
    """
    @notice Close the V1 loan of `_user` with the tokens that V2 lent and send them the rest.
    @param _user Borrower of both loans
    @param _collateral Collateral that V2 takes from its caller after this callback
    @param _debt New V2 debt: the V1 debt plus a margin for the interest accrued until execution
    @param _data ABI-encoded Migration
    @return Zero borrowed tokens and zero collateral from the zap
    """
    migration: Migration = abi_decode(_data, Migration)
    market: ILendFactory.Market = staticcall FACTORY.markets(migration.to_id)
    assert msg.sender == market.controller.address, "Wrong controller"
    assert market.collateral_token.address == staticcall LEGACY_FACTORY.collateral_tokens(
        migration.from_id
    ), "Wrong collateral"
    borrowed_token: IERC20 = market.borrowed_token
    assert borrowed_token.address == staticcall LEGACY_FACTORY.borrowed_tokens(
        migration.from_id
    ), "Wrong borrowed"
    assert staticcall market.amm.price_oracle() >= migration.min_price, "Low price"

    source: address = staticcall LEGACY_FACTORY.controllers(migration.from_id)
    debt: uint256 = staticcall IController(source).debt(_user)
    assert debt > 0 and debt <= _debt, "Invalid debt"
    self._permit(market.collateral_token.address, _user, msg.sender, _collateral, migration.permit)

    assert extcall borrowed_token.approve(source, debt, default_return_value=True)
    extcall LegacyController(source).repay(debt, _user)
    assert staticcall IController(source).debt(_user) == 0, "V1 debt remains"
    assert extcall borrowed_token.transfer(
        _user, staticcall borrowed_token.balanceOf(self), default_return_value=True
    )

    log Migrate(
        user=_user, source=source, destination=msg.sender, collateral=_collateral, debt=_debt
    )
    return [0, 0]


@external
def migrate_shares(
    _from_id: uint256,
    _to_id: uint256,
    _shares: uint256,
    _min_shares: uint256,
    _from_gauge: bool,
    _to_gauge: bool,
    _permit: Permit = empty(Permit),
) -> uint256:
    """
    @notice Redeem the caller's V1 vault shares and deposit the assets in a V2 vault.
            Approve the zap on the V1 vault shares, or on the V1 gauge when the shares
            are staked there, before calling.
    @param _from_id V1 factory index of the market
    @param _to_id V2 factory index of the market
    @param _shares V1 vault shares to redeem
    @param _min_shares Minimum V2 vault shares to receive
    @param _from_gauge Take the V1 shares out of the V1 gauge of the caller
    @param _to_gauge Stake the V2 shares in the V2 gauge for the caller
    @param _permit Signature of the caller for the zap on the V1 gauge, instead of an approval
    @return V2 vault shares minted to the caller or staked for them
    """
    source: address = staticcall LEGACY_FACTORY.vaults(_from_id)
    market: ILendFactory.Market = staticcall FACTORY.markets(_to_id)
    asset: IERC20 = market.borrowed_token
    assert asset.address == staticcall LEGACY_FACTORY.borrowed_tokens(_from_id), "Wrong asset"

    owner: address = msg.sender
    if _from_gauge:
        gauge: address = staticcall LEGACY_FACTORY.gauges(_from_id)
        self._permit(gauge, msg.sender, self, _shares, _permit)
        assert extcall IERC20(gauge).transferFrom(msg.sender, self, _shares)
        extcall LegacyGauge(gauge).withdraw(_shares)
        owner = self
    assets: uint256 = extcall LegacyVault(source).redeem(_shares, self, owner)

    assert extcall asset.approve(market.vault.address, assets, default_return_value=True)
    shares: uint256 = 0
    if _to_gauge:
        gauge: address = staticcall GAUGE_FACTORY.get_gauge_from_lp_token(market.vault.address)
        assert gauge != empty(address), "No gauge"
        shares = extcall market.vault.deposit(assets, self)
        assert extcall market.vault.approve(gauge, shares)
        extcall Gauge(gauge).deposit(shares, msg.sender)
    else:
        shares = extcall market.vault.deposit(assets, msg.sender)
    assert shares >= _min_shares, "Slippage"

    log MigrateShares(
        user=msg.sender,
        source=source,
        destination=market.vault.address,
        assets=assets,
        shares=shares,
    )
    return shares
