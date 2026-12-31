# pragma version 0.4.3
# pragma nonreentrancy on
"""
@title crvUSD Mint V1 to V2 Migration Zap
@author Curve Finance
@license Copyright (c) Curve Finance, 2026 - all rights reserved
@notice Deposit callback of a V2 loan that repays the V1 loan of the same borrower.
        The borrower calls V2 `create_loan(collateral, debt, N, borrower, zap, data)`,
        where data is an ABI-encoded `Migration`. V1 returns the collateral to the
        borrower's wallet and V2 takes `collateral` from the wallet of its caller.
@custom:security Needs no approval from users and keeps no balance between calls. Trusts
                 factory registrations and V2 callback semantics. Deploy before the first
                 V2 registration.
@custom:kill No admin and nothing to revoke. Users exit V1 and V2 directly.
"""

from curve_std.interfaces import IERC20
from curve_stablecoin.interfaces import IAMM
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


# EIP-2612 signature of the borrower for the V2 controller. A zero deadline means none.
struct Permit:
    deadline: uint256
    v: uint8
    r: bytes32
    s: bytes32


struct Migration:
    from_id: uint256  # Global factory index of the V1 market
    to_id: uint256  # Global factory index of the V2 market
    min_price: uint256  # Minimum price_oracle() of the V2 AMM
    permit: Permit


FACTORY: public(immutable(IControllerFactory))
FIRST_V2: public(immutable(uint256))
CRVUSD: immutable(IERC20)
WETH: immutable(address)


@deploy
def __init__(_factory: IControllerFactory):
    FACTORY = _factory
    FIRST_V2 = staticcall _factory.n_collaterals()
    assert FIRST_V2 > 0, "No V1 markets"
    CRVUSD = staticcall _factory.stablecoin()
    WETH = staticcall _factory.WETH()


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
    @notice Close the V1 loan of `_user` with the crvUSD that V2 lent and send them the rest.
    @param _user Borrower of both loans
    @param _collateral Collateral that V2 takes from its caller after this callback
    @param _debt New V2 debt: the V1 debt plus a margin for the interest accrued until execution
    @param _data ABI-encoded Migration
    @return Zero crvUSD and zero collateral from the zap
    """
    migration: Migration = abi_decode(_data, Migration)
    assert migration.from_id < FIRST_V2 and migration.to_id >= FIRST_V2, "Wrong direction"
    assert msg.sender == staticcall FACTORY.controllers(migration.to_id), "Wrong controller"
    token: address = staticcall FACTORY.collaterals(migration.from_id)
    assert token == staticcall FACTORY.collaterals(migration.to_id), "Wrong collateral"
    amm: IAMM = IAMM(staticcall FACTORY.amms(migration.to_id))
    assert staticcall amm.price_oracle() >= migration.min_price, "Low price"

    source: address = staticcall FACTORY.controllers(migration.from_id)
    debt: uint256 = staticcall IController(source).debt(_user)
    assert debt > 0 and debt <= _debt, "Invalid debt"
    self._permit(token, _user, msg.sender, _collateral, migration.permit)

    assert extcall CRVUSD.approve(source, debt)
    if token == WETH:
        # V1 defaults to native ETH. Keep it wrapped for the V2 AMM.
        extcall EthController(source).repay(debt, _user, max_value(int256), False)
    else:
        extcall LegacyController(source).repay(debt, _user)
    assert staticcall IController(source).debt(_user) == 0, "V1 debt remains"
    assert extcall CRVUSD.transfer(_user, staticcall CRVUSD.balanceOf(self))

    log Migrate(
        user=_user, source=source, destination=msg.sender, collateral=_collateral, debt=_debt
    )
    return [0, 0]
