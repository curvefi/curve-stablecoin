# pragma version 0.4.3
"""
@title Peg Keeper V3
@author Curve.Fi
@license MIT
@notice Stabilizes crvUSD price in a 2-coin StableSwap pool by providing or withdrawing crvUSD
@dev Diff from PegKeeper V2:
    1. Pool imbalance is measured in rate-normalized units via `stored_rates()`,
       so yield-bearing / oraclized StableSwap-NG pools are supported.
       Legacy pools (no rate oracle) use constant rates derived from coin decimals.
       MetaNG pools are not supported: they pass the NG probe but take uint256[2] arrays.
    2. Profit is accounted in crvUSD: lp_balance * virtual_price - debt.
    3. Every provide / withdraw must earn at least a minimal profit relative to the moved amount
       (separate entry and exit thresholds), otherwise update() reverts. Caller's share is paid
       from the whole profit.
    4. withdraw_profit() pays crvUSD from the idle balance and converts the paid amount into debt
       backed by LP tokens, instead of transferring surplus LP tokens.
    5. Debt ceiling cuts are honored passively: idle crvUSD a cut requires to burn is reserved
       and never provided or paid out, anyone burns it via factory.rug_debt_ceiling().
       undrawn() reports the idle crvUSD the regulator should count, 0 once the ceiling is 0.
    6. Donated paired coin is deposited into the pool: 50/50 by value with idle crvUSD while crvUSD
       is scarce (subject to provide_allowed()), paired coin only while crvUSD is abundant.
       LP minted above the crvUSD part is Peg Keeper's profit.
    7. rolling_delta() reports crvUSD provided minus withdrawn over the last delta_window
       seconds, forgotten linearly since the last action, so the regulator can cap the rate.
    8. The provide threshold is raised by the discount of the paired coin to the aggregated
       crvUSD price of the regulator's aggregator (aggregated price over the pool EMA price)
       beyond discount_tolerance: the keeper does not buy a coin cheaper than the other stables
       unless the pool pays for the discount. The aggregate includes this pool, so the discount
       is read at (1 - pool weight) of its full size, about the paired coin share of the LP
       taken.
@custom:kill Regulator can ban provide and / or withdraw via provide_allowed() / withdraw_allowed().
    Owner can switch the regulator (e.g. to PegKeeperOffboarding to leave only withdrawals).
    To retire a keeper, ban provide first and keep the debt ceiling: update() and withdraw_profit()
    then unwind debt and pay out profit by themselves, and the ceiling cut afterwards reserves
    all idle crvUSD for the rug. Cutting the ceiling first reserves every withdrawn crvUSD, so
    the profit stays in LP until offload_lp(). After offload_lp() remove the keeper from the
    regulator: the hole stays in debt() and would keep counting in the regulator's total debt.
    Factory can always pull idle crvUSD back by cutting the debt ceiling; with the ceiling at 0 the
    keeper can only withdraw, and owner can move all LP tokens out via offload_lp() to unwind them
    elsewhere (e.g. paired coin depeg); the hole stays in debt and is tracked by the factory as
    debt_ceiling_residual until crvUSD is returned to the keeper and burned via rug; anyone books
    the burn via sync_debt(). Owner can at any time move out donated paired coin via
    recover_donation() and crvUSD above what the factory minted via recover_excess().
@custom:security Pool is trusted (Curve StableSwap), including its rate oracle: profit is valued
    at the pool virtual price, so a rate that can be inflated within one transaction would let
    withdraw_profit() pay crvUSD the LP does not back. Regulator is trusted and set by owner,
    and so is its aggregator, which prices the paired coin discount.
    The virtual price can fall when the rate of the paired coin falls or when A is ramped down
    on an imbalanced pool: debt is then backed by less LP value until profit covers the gap.
    Caller reward is paid in LP tokens valued at the pool virtual price.
    Ownership is two-step (snekmate ownable_2step); renounce_ownership is not exported.
@custom:version 3.0.0
"""

from snekmate.auth import ownable
from snekmate.auth import ownable_2step

initializes: ownable
initializes: ownable_2step[ownable := ownable]
exports: (
    ownable_2step.owner,
    ownable_2step.pending_owner,
    ownable_2step.transfer_ownership,
    ownable_2step.accept_ownership,
)


interface Aggregator:
    def price() -> uint256: view


interface Regulator:
    def stablecoin() -> address: view
    def aggregator() -> Aggregator: view
    def provide_allowed(_pk: address = msg.sender) -> uint256: view
    def withdraw_allowed(_pk: address = msg.sender) -> uint256: view
    def fee_receiver() -> address: view


interface CurvePool:
    def balances(_i: uint256) -> uint256: view
    def coins(_i: uint256) -> address: view
    def stored_rates() -> DynArray[uint256, MAX_COINS]: view
    def get_virtual_price() -> uint256: view
    def balanceOf(_owner: address) -> uint256: view
    def transfer(_to: address, _value: uint256) -> bool: nonpayable


interface CurvePoolOld:
    def price_oracle() -> uint256: view
    def calc_token_amount(_amounts: uint256[2], _is_deposit: bool) -> uint256: view
    def add_liquidity(_amounts: uint256[2], _min_mint_amount: uint256) -> uint256: nonpayable
    def remove_liquidity_imbalance(
        _amounts: uint256[2], _max_burn_amount: uint256
    ) -> uint256: nonpayable


interface CurvePoolNG:
    def price_oracle(_i: uint256) -> uint256: view
    def calc_token_amount(
        _amounts: DynArray[uint256, MAX_COINS], _is_deposit: bool
    ) -> uint256: view
    def add_liquidity(
        _amounts: DynArray[uint256, MAX_COINS], _min_mint_amount: uint256
    ) -> uint256: nonpayable
    def remove_liquidity_imbalance(
        _amounts: DynArray[uint256, MAX_COINS], _max_burn_amount: uint256
    ) -> uint256: nonpayable


interface Factory:  # ControllerFactory
    def debt_ceiling(_of: address) -> uint256: view
    def debt_ceiling_residual(_of: address) -> uint256: view
    def stablecoin() -> address: view
    def rug_debt_ceiling(_to: address): nonpayable


interface ERC20:
    def approve(_spender: address, _amount: uint256) -> bool: nonpayable
    def transfer(_to: address, _value: uint256) -> bool: nonpayable
    def balanceOf(_owner: address) -> uint256: view
    def decimals() -> uint256: view


event Provide:
    amount: uint256


event Withdraw:
    amount: uint256


event Profit:
    amount: uint256


event UpdateProfit:
    profit: uint256  # of the provide / withdraw, in crvUSD
    caller_profit: uint256  # beneficiary's share of it, paid in LP tokens


event SetNewActionDelay:
    action_delay: uint256


event SetNewCallerShare:
    caller_share: uint256


event SetNewMinProfit:
    provide_min_profit: uint256
    withdraw_min_profit: uint256


event SetNewDiscountTolerance:
    discount_tolerance: uint256


event SetNewRegulator:
    regulator: address


event SetNewDeltaWindow:
    delta_window: uint256


event DepositDonation:
    paired_amount: uint256
    pegged_amount: uint256
    lp_amount: uint256


event OffloadLP:
    receiver: indexed(address)
    lp_amount: uint256
    debt: uint256


event SyncDebt:
    debt: uint256


event Recover:
    token: indexed(address)
    receiver: indexed(address)
    amount: uint256


struct BalanceDiff:
    amount: uint256  # imbalance in units of pegged coin
    deficit: bool  # True if pegged coin is scarce in the pool


PRECISION: constant(uint256) = 10**18
MAX_COINS: constant(uint256) = 8
IMBALANCE_FRACTION: constant(uint256) = 5  # move 1/5 of the pool imbalance per call
MAX_DONATION_LOSS: constant(uint256) = 10**14  # 1bp of deposited value

# Pool
POOL: immutable(CurvePool)
I: immutable(uint256)  # index of pegged in pool
PEGGED: immutable(ERC20)
PAIRED: immutable(ERC20)  # the second coin of the pool
IS_INVERSE: public(immutable(bool))
IS_NG: public(immutable(bool))  # Interface for CurveStableSwapNG
RATES: immutable(uint256[2])  # Constant rates for legacy pools: 10 ** (36 - decimals)
FACTORY: immutable(Factory)

# Accounting
regulator: public(Regulator)
action_delay: public(uint256)  # Time between providing / withdrawing coins
last_change: public(uint256)
debt: public(uint256)  # crvUSD provided into the pool and not yet withdrawn

# Rolling delta
MAX_DELTA_WINDOW: constant(uint256) = 86400  # 1 day
delta_window: public(uint256)  # seconds over which moved crvUSD is remembered, 0 = off
recorded_delta: int256  # crvUSD provided minus withdrawn, as of last_change

# Profit
SHARE_PRECISION: constant(uint256) = 10**5  # 100% = 10 ** 5
MAX_MIN_PROFIT: constant(uint256) = PRECISION // 100  # 1% of the moved amount
caller_share: public(uint256)
provide_min_profit: public(uint256)  # min profit per provided crvUSD, with PRECISION
withdraw_min_profit: public(uint256)  # min profit per withdrawn crvUSD, with PRECISION
MAX_DISCOUNT_TOLERANCE: constant(uint256) = PRECISION // 100  # 1%
# Paired coin discount to the aggregated price ignored as noise, with PRECISION
discount_tolerance: public(uint256)


@deploy
def __init__(
    _pool: CurvePool,
    _caller_share: uint256,
    _provide_min_profit: uint256,
    _withdraw_min_profit: uint256,
    _factory: Factory,
    _regulator: Regulator,
    _owner: address,
):
    """
    @notice Contract constructor
    @param _pool StableSwap pool with 2 coins, one of them is the stablecoin being pegged
    @param _caller_share Caller's share of profit, with SHARE_PRECISION
    @param _provide_min_profit Min profit per provided crvUSD, with PRECISION
    @param _withdraw_min_profit Min profit per withdrawn crvUSD, with PRECISION
    @param _factory Factory which should be able to take coins away
    @param _regulator Peg Keeper Regulator
    @param _owner Owner account
    """
    assert _factory.address != empty(address)  # dev: bad factory
    assert _regulator.address != empty(address)  # dev: bad regulator
    assert _owner != empty(address)  # dev: bad owner

    POOL = _pool
    FACTORY = _factory
    pegged: ERC20 = ERC20(staticcall _regulator.stablecoin())
    assert staticcall _factory.stablecoin() == pegged.address  # dev: factory mints another coin
    PEGGED = pegged
    assert extcall pegged.approve(_pool.address, max_value(uint256), default_return_value=True)
    # Allow factory to rug debt ceiling
    assert extcall pegged.approve(_factory.address, max_value(uint256), default_return_value=True)

    coins: ERC20[2] = [ERC20(staticcall _pool.coins(0)), ERC20(staticcall _pool.coins(1))]
    assert pegged in coins  # dev: pegged not in pool
    I = 0 if coins[0] == pegged else 1
    IS_INVERSE = I == 0
    PAIRED = coins[1 - I]
    # for donations
    assert extcall PAIRED.approve(_pool.address, max_value(uint256), default_return_value=True)
    # crvUSD amounts are compared with pool value at par
    assert staticcall pegged.decimals() == 18  # dev: pegged rate is not 1
    RATES = [
        10**(36 - staticcall coins[0].decimals()),
        10**(36 - staticcall coins[1].decimals()),
    ]

    IS_NG = raw_call(
        _pool.address,
        abi_encode(convert(0, uint256), method_id=method_id("price_oracle(uint256)")),
        revert_on_failure=False,
    )
    if IS_NG:
        rates: DynArray[uint256, MAX_COINS] = staticcall _pool.stored_rates()
        assert len(rates) == 2  # dev: not a 2-coin pool
        assert rates[I] == PRECISION  # dev: pegged rate is not 1
    else:
        assert staticcall CurvePoolOld(_pool.address).price_oracle() > 0  # dev: no price oracle
        assert not raw_call(
            _pool.address,
            abi_encode(convert(2, uint256), method_id=method_id("coins(uint256)")),
            revert_on_failure=False,
            is_static_call=True,
        )  # dev: not a 2-coin pool

    ownable.__init__()
    ownable_2step.__init__()
    ownable._transfer_ownership(_owner)

    self.regulator = _regulator
    log SetNewRegulator(regulator=_regulator.address)

    assert _caller_share <= SHARE_PRECISION  # dev: bad part value
    self.caller_share = _caller_share
    log SetNewCallerShare(caller_share=_caller_share)

    assert _provide_min_profit <= MAX_MIN_PROFIT  # dev: bad min profit
    assert _withdraw_min_profit <= MAX_MIN_PROFIT  # dev: bad min profit
    self.provide_min_profit = _provide_min_profit
    self.withdraw_min_profit = _withdraw_min_profit
    log SetNewMinProfit(
        provide_min_profit=_provide_min_profit, withdraw_min_profit=_withdraw_min_profit
    )
    self.discount_tolerance = 10**14  # 1 bp
    log SetNewDiscountTolerance(discount_tolerance=10**14)

    self.action_delay = 12  # 1 block
    log SetNewActionDelay(action_delay=12)

    self.delta_window = 600  # 10 minutes
    log SetNewDeltaWindow(delta_window=600)


@external
@view
def factory() -> address:
    return FACTORY.address


@external
@view
def pegged() -> address:
    """
    @return Address of stablecoin being pegged
    """
    return PEGGED.address


@external
@view
def paired() -> address:
    """
    @return Address of the second coin of the pool
    """
    return PAIRED.address


@external
@view
def pool() -> CurvePool:
    """
    @return StableSwap pool being used
    """
    return POOL


# ------------------------------ Profit accounting -----------------------------


@internal
@view
def _lp_value(_virtual_price: uint256) -> uint256:
    """
    @notice Value of LP tokens held, in crvUSD at the given pool virtual price (rounded down)
    """
    return staticcall POOL.balanceOf(self) * _virtual_price // PRECISION


@internal
@view
def _calc_profit() -> uint256:
    """
    @notice Calculate PegKeeper's profit using current values
    """
    lp_value: uint256 = self._lp_value(staticcall POOL.get_virtual_price())
    return lp_value - min(lp_value, self.debt)


@internal
@view
def _paired_discount() -> uint256:
    """
    @notice Discount of the paired coin to the aggregated crvUSD price beyond discount_tolerance,
        with PRECISION
    @dev Paired coin price = aggregated crvUSD price (regulator's aggregator) divided by the
        pool EMA price of crvUSD in the paired coin
    """
    pool_price: uint256 = (
        staticcall CurvePoolNG(POOL.address).price_oracle(0)
        if IS_NG
        else staticcall CurvePoolOld(POOL.address).price_oracle()
    )
    price: uint256 = staticcall (staticcall self.regulator.aggregator()).price()

    if IS_INVERSE:
        price = price * pool_price // PRECISION
    else:
        price = price * PRECISION // pool_price
    discount: uint256 = PRECISION - min(PRECISION, price)
    return discount - min(discount, self.discount_tolerance)


@internal
@view
def _min_profit(_amount: uint256, _deficit: bool) -> uint256:
    """
    @notice Min profit required for moving _amount: entry (provide) or exit (withdraw) threshold.
        Entry adds the paired coin discount to the aggregated price
    @dev Rounded down
    """
    min_profit: uint256 = (
        self.provide_min_profit + self._paired_discount() if _deficit else self.withdraw_min_profit
    )
    return _amount * min_profit // PRECISION


@external
@view
def calc_profit() -> uint256:
    """
    @notice Calculate generated profit in crvUSD. Does NOT include already withdrawn profit
    @return Amount of generated profit
    """
    return self._calc_profit()


# ------------------------------- Rolling delta ---------------------------------


@internal
@view
def _rolling_delta() -> int256:
    """
    @notice crvUSD provided minus withdrawn, forgotten linearly over delta_window since the
        last action
    @dev Each action restarts the clock for the whole remaining sum, so with frequent actions
        the sum decays exponentially with a time constant of about delta_window and an amount
        can be remembered for longer than one window. A full limit used at once frees up
        linearly, so up to twice the limit can be provided within a single window
    """
    window: uint256 = self.delta_window
    elapsed: uint256 = block.timestamp - self.last_change
    if elapsed >= window:
        return 0
    return self.recorded_delta * convert(window - elapsed, int256) // convert(window, int256)


@internal
def _record_delta(_amount: uint256, _provided: bool):
    """
    @notice Add provided or subtract withdrawn crvUSD to the rolling delta and mark the action time
    """
    change: int256 = self._rolling_delta()
    if _provided:
        change += convert(_amount, int256)
    else:
        change -= convert(_amount, int256)
    self.recorded_delta = change
    self.last_change = block.timestamp


@external
@view
def rolling_delta() -> int256:
    """
    @notice crvUSD provided minus withdrawn over the last delta_window seconds, forgotten linearly
    @return Signed amount of crvUSD, provided minus withdrawn
    """
    return self._rolling_delta()


# -------------------------------- Debt ceiling ---------------------------------


@internal
@view
def _idle(_ceiling: uint256) -> uint256:
    """
    @notice Idle crvUSD above what a pending debt ceiling cut burns: that part is reserved,
        anyone burns it via factory.rug_debt_ceiling()
    @dev residual >= ceiling always: the factory mints up to the ceiling and burns down to it
    """
    balance: uint256 = staticcall PEGGED.balanceOf(self)
    to_rug: uint256 = staticcall FACTORY.debt_ceiling_residual(self) - _ceiling
    return balance - min(balance, to_rug)


@internal
@view
def _undrawn() -> uint256:
    """
    @notice Idle crvUSD the keeper may use, 0 with the ceiling at 0 (decommissioned keeper)
    """
    ceiling: uint256 = staticcall FACTORY.debt_ceiling(self)
    if ceiling == 0:
        # All the residual is reserved for the rug, so _idle() is the balance above it: excess
        # (donation, offloaded LP proceeds above the hole). It leaves via recover_excess() and
        # must not become debt, which sync_debt() equates to the residual
        return 0
    return self._idle(ceiling)


@external
@view
def undrawn() -> uint256:
    """
    @notice crvUSD the keeper may still provide, i.e. turn into debt, as the regulator counts it
    """
    return self._undrawn()


# ------------------------------------- Pool ------------------------------------


@internal
@view
def _rates() -> uint256[2]:
    """
    @notice Rates to normalize pool balances to 18 decimals: `stored_rates()` for NG pools
        (includes rate oracle), constant for legacy pools
    """
    if IS_NG:
        rates: DynArray[uint256, MAX_COINS] = staticcall POOL.stored_rates()
        return [rates[0], rates[1]]
    return RATES


@internal
@view
def _to_pegged(_paired: uint256, _rates: uint256[2]) -> uint256:
    """
    @notice Amount of pegged coin with the same value as _paired of paired coin
    """
    return _paired * _rates[1 - I] // _rates[I]


@internal
@view
def _to_paired(_pegged: uint256, _rates: uint256[2]) -> uint256:
    """
    @notice Amount of paired coin with the same value as _pegged of pegged coin
    """
    return _pegged * _rates[I] // _rates[1 - I]


@internal
@view
def _calc_token_amount(_amounts: uint256[2], _is_deposit: bool) -> uint256:
    if IS_NG:
        return staticcall CurvePoolNG(POOL.address).calc_token_amount(
            [_amounts[0], _amounts[1]], _is_deposit
        )
    return staticcall CurvePoolOld(POOL.address).calc_token_amount(_amounts, _is_deposit)


@internal
def _add_liquidity(_amounts: uint256[2]):
    if IS_NG:
        extcall CurvePoolNG(POOL.address).add_liquidity([_amounts[0], _amounts[1]], 0)
    else:
        extcall CurvePoolOld(POOL.address).add_liquidity(_amounts, 0)


@internal
def _remove_liquidity_imbalance(_amount: uint256):
    if IS_NG:
        amounts: DynArray[uint256, 2] = [0, 0]
        amounts[I] = _amount
        extcall CurvePoolNG(POOL.address).remove_liquidity_imbalance(amounts, max_value(uint256))
    else:
        amounts: uint256[2] = empty(uint256[2])
        amounts[I] = _amount
        extcall CurvePoolOld(POOL.address).remove_liquidity_imbalance(amounts, max_value(uint256))


# ------------------------------------ Update -----------------------------------


@internal
@view
def _balance_diff() -> BalanceDiff:
    """
    @notice Pool imbalance measured in rate-normalized units (supports yield-bearing coins)
    @dev Returned in raw units of the pegged coin because PK always moves coin I.
        Rounded down so we never try to move more value than the observed imbalance.
    """
    rates: uint256[2] = self._rates()
    pegged: uint256 = staticcall POOL.balances(I) * rates[I] // PRECISION
    paired: uint256 = staticcall POOL.balances(1 - I) * rates[1 - I] // PRECISION
    return BalanceDiff(
        amount=(max(pegged, paired) - min(pegged, paired)) * PRECISION // rates[I],
        deficit=paired > pegged,
    )


@internal
@view
def _allowed(_deficit: bool) -> uint256:
    """
    @notice Amount of crvUSD the regulator allows to provide (deficit) or withdraw
    """
    if _deficit:
        return staticcall self.regulator.provide_allowed()
    return staticcall self.regulator.withdraw_allowed()


@internal
@view
def _calc_caller_profit(_amount: uint256, _deficit: bool) -> uint256:
    """
    @notice Calculate caller's share of profit in crvUSD from calling update()
    @dev Provide adds LP and debt, withdraw removes both, so the change of (lp_value - debt)
        is the difference between LP value moved and crvUSD moved. Returns 0 if below the min
    """
    virtual_price: uint256 = staticcall POOL.get_virtual_price()

    amount: uint256 = 0
    if _deficit:
        amount = min(_amount, self._undrawn())
    else:
        amount = min(min(_amount, self.debt), self._lp_value(virtual_price))

    amounts: uint256[2] = empty(uint256[2])
    amounts[I] = amount
    lp_balance_diff: uint256 = self._calc_token_amount(amounts, _deficit)

    value_diff: uint256 = lp_balance_diff * virtual_price // PRECISION  # LP moved, in crvUSD
    profit: uint256 = (
        value_diff - min(value_diff, amount) if _deficit else amount - min(amount, value_diff)
    )
    if profit < self._min_profit(amount, _deficit):
        return 0
    return profit * self.caller_share // SHARE_PRECISION


@external
@view
def estimate_caller_profit() -> uint256:
    """
    @notice Estimate profit from calling update()
    @dev Not precise: values the moved LP at the virtual price before the action, while
        update() measures all LP held at the virtual price after it (fees of the keeper's own
        action raise it), ignores the pool rounding of burned LP and reads the paired coin
        discount before the action. So the estimate is usually lower and can return 0 for an
        update that passes near the threshold. For NG pools calc_token_amount() rounds A down
        during a ramp and the estimate can exceed what update() earns
    @return Expected amount of profit in crvUSD going to beneficiary
    """
    if self.last_change + self.action_delay > block.timestamp:
        return 0

    diff: BalanceDiff = self._balance_diff()
    amount: uint256 = min(diff.amount // IMBALANCE_FRACTION, self._allowed(diff.deficit))
    return self._calc_caller_profit(amount, diff.deficit)


@internal
def _provide(_amount: uint256) -> uint256:
    """
    @notice Implementation of provide
    @dev Coins should be already in the contract and the amount limited by the caller
    @return Amount of crvUSD provided
    """
    if _amount == 0:
        return 0

    amounts: uint256[2] = empty(uint256[2])
    amounts[I] = _amount
    self._add_liquidity(amounts)

    self._record_delta(_amount, True)
    self.debt += _amount
    log Provide(amount=_amount)
    return _amount


@internal
def _withdraw(_amount: uint256) -> uint256:
    """
    @notice Implementation of withdraw
    @return Amount of crvUSD withdrawn
    """
    debt: uint256 = self.debt
    amount: uint256 = min(_amount, debt)
    if amount == 0:
        return 0

    self._remove_liquidity_imbalance(amount)

    self._record_delta(amount, False)
    self.debt = debt - amount
    log Withdraw(amount=amount)
    return amount


@external
@nonreentrant
def update(_beneficiary: address = msg.sender) -> uint256:
    """
    @notice Provide or withdraw coins from the pool to stabilize it
    @dev Reverts if the action is unprofitable or profit per moved crvUSD is below threshold.
        Beneficiary gets caller_share of the profit
    @param _beneficiary Beneficiary address
    @return Profit in crvUSD received by beneficiary (paid in LP tokens at virtual price)
    """
    if self.last_change + self.action_delay > block.timestamp:
        return 0

    diff: BalanceDiff = self._balance_diff()
    lp_value: uint256 = self._lp_value(staticcall POOL.get_virtual_price())
    debt: uint256 = self.debt

    allowed: uint256 = self._allowed(diff.deficit)
    assert allowed > 0, "Regulator ban"
    amount: uint256 = min(diff.amount // IMBALANCE_FRACTION, allowed)
    if diff.deficit:
        amount = self._provide(min(amount, self._undrawn()))  # this dumps stablecoin
    else:
        # Up to LP value: then a profitable withdraw always has enough LP to burn and to pay
        amount = self._withdraw(min(amount, lp_value))  # this pumps stablecoin

    virtual_price: uint256 = staticcall POOL.get_virtual_price()
    after: uint256 = self._lp_value(virtual_price) + debt  # change of (lp_value - debt), unclamped
    before: uint256 = lp_value + self.debt
    assert after > before, "peg unprofitable"
    profit: uint256 = after - before
    assert profit >= self._min_profit(amount, diff.deficit), "profit below min"

    caller_profit: uint256 = profit * self.caller_share // SHARE_PRECISION
    if caller_profit > 0:
        lp_amount: uint256 = caller_profit * PRECISION // virtual_price
        assert extcall POOL.transfer(_beneficiary, lp_amount)

    log UpdateProfit(profit=profit, caller_profit=caller_profit)
    return caller_profit


# ---------------------------------- Donations ----------------------------------


@internal
def _deposit_donation() -> uint256:
    """
    @notice Deposit donated paired coin into the pool.
        crvUSD scarce: 50/50 by value with idle crvUSD (crvUSD part is debt).
        crvUSD abundant: paired coin only, up to 1/5 of the imbalance per call, no debt.
        Silently does nothing if there is nothing to deposit, the regulator does not allow the
        provide, or the pool refuses the deposit for any reason, e.g. it would mint less than
        MAX_DONATION_LOSS tolerates. Reverts only if the regulator or the pool views revert
    @dev Both branches move the pool towards balance and earn the scarce coin premium;
        the loss in a balanced pool is bounded by fee / 2 on the deposit.
        The crvUSD part is capped by provide_allowed() per call but is not recorded in the
        rolling delta and is not an action for action_delay: anyone can trigger a deposit with
        dust, and recording would let them postpone update() and slow the forgetting down.
        Passing the cap this way costs the donor the same value of the paired coin
    @return Amount of LP tokens minted
    """
    paired: uint256 = staticcall PAIRED.balanceOf(self)
    if paired == 0:
        return 0

    rates: uint256[2] = self._rates()
    diff: BalanceDiff = self._balance_diff()
    pegged: uint256 = 0
    if diff.deficit:
        # crvUSD is scarce: 50/50 by value, crvUSD part is a provide
        pegged = min(self._to_pegged(paired, rates), self._undrawn())
        pegged = min(pegged, staticcall self.regulator.provide_allowed())
        if pegged == 0:
            return 0
        paired = self._to_paired(pegged, rates)
    else:
        # crvUSD is abundant: paired coin only, like a withdraw for the pool price, no debt
        paired = min(paired, self._to_paired(diff.amount // IMBALANCE_FRACTION, rates))
        if paired == 0:
            return 0
    amounts: uint256[2] = empty(uint256[2])
    amounts[I] = pegged
    amounts[1 - I] = paired
    value: uint256 = pegged + self._to_pegged(paired, rates)
    min_mint_amount: uint256 = (
        value * (PRECISION - MAX_DONATION_LOSS) // staticcall POOL.get_virtual_price()
    )

    # min_mint_amount is checked by the pool: a failed call is a skipped deposit
    data: Bytes[164] = b""
    if IS_NG:
        ng_amounts: DynArray[uint256, 2] = [amounts[0], amounts[1]]
        data = abi_encode(
            ng_amounts, min_mint_amount, method_id=method_id("add_liquidity(uint256[],uint256)")
        )
    else:
        data = abi_encode(
            amounts, min_mint_amount, method_id=method_id("add_liquidity(uint256[2],uint256)")
        )
    success: bool = False
    response: Bytes[32] = b""
    success, response = raw_call(POOL.address, data, max_outsize=32, revert_on_failure=False)
    if not success:
        return 0

    lp_amount: uint256 = convert(response, uint256)
    self.debt += pegged
    log DepositDonation(paired_amount=paired, pegged_amount=pegged, lp_amount=lp_amount)
    return lp_amount


@external
@nonreentrant
def deposit_donation() -> uint256:
    """
    @notice Deposit donated paired coin into the pool. Callable by anyone
    @return Amount of LP tokens minted, 0 if nothing was deposited
    """
    return self._deposit_donation()


# ------------------------------- Withdraw profit -------------------------------


@external
@nonreentrant
def withdraw_profit(_deposit_donation: bool = True) -> uint256:
    """
    @notice Withdraw profit generated by Peg Keeper in crvUSD
    @dev Profit is paid from the idle crvUSD balance and the same amount is added to debt,
        so LP tokens keep backing the whole debt and (debt + idle balance) does not change.
        Limited by the idle balance above a pending debt ceiling cut; the rest can be
        withdrawn after the next withdraw.
    @param _deposit_donation Deposit donated paired coin first, skipped silently if the pool
        refuses it. Pass False if the deposit itself reverts (e.g. the regulator does)
    @return Amount of crvUSD sent to fee receiver
    """
    if _deposit_donation:
        self._deposit_donation()

    amount: uint256 = min(self._calc_profit(), self._undrawn())
    if amount == 0:
        return 0

    self.debt += amount
    assert extcall PEGGED.transfer(
        staticcall self.regulator.fee_receiver(), amount, default_return_value=True
    )

    log Profit(amount=amount)
    return amount


# --------------------------------- Offload LP ----------------------------------


@external
@nonreentrant
def offload_lp(_receiver: address) -> uint256:
    """
    @notice Move all LP tokens out to unwind them elsewhere, e.g. when the paired coin is depegged
        and withdrawing crvUSD from the pool is not an option. Only transfers LP, does not swap it.
        Only after the DAO has cut the debt ceiling to 0, i.e. decommissioned this keeper
    @dev debt is kept: it is the hole the factory tracks as debt_ceiling_residual until crvUSD
        is sent back to the keeper and burned via rug, booked by sync_debt(). crvUSD sent back
        can not be provided again. Raising the debt ceiling before the hole is closed mints only
        the part above the residual and leaves the hole unbacked, so close it first
    @param _receiver Receiver of LP tokens
    @return Amount of LP tokens transferred
    """
    ownable._check_owner()
    assert staticcall FACTORY.debt_ceiling(self) == 0  # dev: debt ceiling is not zero
    assert _receiver != empty(address)  # dev: bad receiver

    lp_amount: uint256 = staticcall POOL.balanceOf(self)
    assert extcall POOL.transfer(_receiver, lp_amount)
    log OffloadLP(receiver=_receiver, lp_amount=lp_amount, debt=self.debt)
    return lp_amount


@external
@nonreentrant
def sync_debt() -> uint256:
    """
    @notice Burn idle crvUSD via the factory rug and set debt to what the factory still misses.
        Only with the debt ceiling at 0: the factory then burns up to the residual and mints
        nothing, so the residual left is exactly the crvUSD the keeper put in circulation and
        has not returned (the hole after offload_lp(), or debt still backed by LP). crvUSD
        donated to the keeper is burned too and shrinks the debt
    @return Debt after the sync
    """
    assert staticcall FACTORY.debt_ceiling(self) == 0  # dev: debt ceiling is not zero

    extcall FACTORY.rug_debt_ceiling(self)
    debt: uint256 = staticcall FACTORY.debt_ceiling_residual(self)
    self.debt = debt
    log SyncDebt(debt=debt)
    return debt


# ----------------------------------- Recover -----------------------------------


@internal
def _recover(_token: ERC20, _receiver: address, _amount: uint256) -> uint256:
    assert _receiver != empty(address)  # dev: bad receiver
    if _amount > 0:
        assert extcall _token.transfer(_receiver, _amount, default_return_value=True)
        log Recover(token=_token.address, receiver=_receiver, amount=_amount)
    return _amount


@external
@nonreentrant
def recover_donation(_receiver: address) -> uint256:
    """
    @notice Move out donated paired coin that was not deposited
    @param _receiver Receiver of paired coin
    @return Amount of paired coin transferred
    """
    ownable._check_owner()
    return self._recover(PAIRED, _receiver, staticcall PAIRED.balanceOf(self))


@external
@nonreentrant
def recover_excess(_receiver: address) -> uint256:
    """
    @notice Move out crvUSD held above what the factory minted: donations and offloaded LP
        proceeds above the hole
    @dev Excess is idle + min(debt, lp_value) - ceiling, where idle excludes the crvUSD a pending
        debt ceiling cut burns (residual is never below the ceiling, so the ceiling is what stays
        allocated): crvUSD in the pool is still the factory's and counts only as far as LP covers
        it, so a hole is closed before anything is excess. Only the part of the excess that is
        idle can leave now.
        The pool is not touched once no LP is held (after offload_lp), so a broken rate oracle
        does not block the recovery
    @param _receiver Receiver of crvUSD
    @return Amount of crvUSD transferred
    """
    ownable._check_owner()
    ceiling: uint256 = staticcall FACTORY.debt_ceiling(self)
    idle: uint256 = self._idle(ceiling)
    backed: uint256 = 0
    if self.debt > 0 and staticcall POOL.balanceOf(self) > 0:
        backed = min(self.debt, self._lp_value(staticcall POOL.get_virtual_price()))
    total: uint256 = idle + backed
    excess: uint256 = total - min(total, ceiling)
    return self._recover(PEGGED, _receiver, min(excess, idle))


# ------------------------------- Owner methods --------------------------------


@external
def set_new_action_delay(_new_action_delay: uint256):
    """
    @notice Set new action delay
    @param _new_action_delay Action delay in seconds
    """
    ownable._check_owner()

    self.action_delay = _new_action_delay

    log SetNewActionDelay(action_delay=_new_action_delay)


@external
def set_new_delta_window(_new_delta_window: uint256):
    """
    @notice Set new window over which moved crvUSD is remembered
    @dev The sum remembered so far is carried over as of now and forgotten over the new window;
        the change counts as an action for action_delay
    @param _new_delta_window Window in seconds, 0 disables the memory
    """
    ownable._check_owner()
    assert _new_delta_window <= MAX_DELTA_WINDOW  # dev: bad window

    self._record_delta(0, True)  # forget over the old window up to now
    self.delta_window = _new_delta_window

    log SetNewDeltaWindow(delta_window=_new_delta_window)


@external
def set_new_caller_share(_new_caller_share: uint256):
    """
    @notice Set new update caller's part
    @param _new_caller_share Part with SHARE_PRECISION
    """
    ownable._check_owner()
    assert _new_caller_share <= SHARE_PRECISION  # dev: bad part value

    self.caller_share = _new_caller_share

    log SetNewCallerShare(caller_share=_new_caller_share)


@external
def set_new_discount_tolerance(_new_discount_tolerance: uint256):
    """
    @notice Set the paired coin discount to the aggregated price that is ignored as noise
    @param _new_discount_tolerance Discount with PRECISION
    """
    ownable._check_owner()
    assert _new_discount_tolerance <= MAX_DISCOUNT_TOLERANCE  # dev: bad tolerance

    self.discount_tolerance = _new_discount_tolerance

    log SetNewDiscountTolerance(discount_tolerance=_new_discount_tolerance)


@external
def set_new_min_profit(_provide_min_profit: uint256, _withdraw_min_profit: uint256):
    """
    @notice Set new entry / exit profit thresholds
    @param _provide_min_profit Min profit per provided crvUSD, with PRECISION
    @param _withdraw_min_profit Min profit per withdrawn crvUSD, with PRECISION
    """
    ownable._check_owner()
    assert _provide_min_profit <= MAX_MIN_PROFIT  # dev: bad min profit
    assert _withdraw_min_profit <= MAX_MIN_PROFIT  # dev: bad min profit

    self.provide_min_profit = _provide_min_profit
    self.withdraw_min_profit = _withdraw_min_profit

    log SetNewMinProfit(
        provide_min_profit=_provide_min_profit, withdraw_min_profit=_withdraw_min_profit
    )


@external
def set_new_regulator(_new_regulator: Regulator):
    """
    @notice Set new peg keeper regulator
    """
    ownable._check_owner()
    assert _new_regulator.address != empty(address)  # dev: bad regulator

    self.regulator = _new_regulator
    log SetNewRegulator(regulator=_new_regulator.address)
