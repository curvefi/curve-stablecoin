import math
from decimal import ROUND_CEILING, Decimal, localcontext

from hypothesis import assume
from hypothesis import note
from hypothesis.strategies import (
    SearchStrategy,
    composite,
    decimals,
    integers,
    one_of,
    builds,
)

from tests.utils.constants import (
    MAX_UINT256,
    MIN_A,
    MAX_A,
    MIN_AMM_FEE,
    WAD,
    MIN_TICKS,
    MAX_TICKS,
)
from tests.utils.deployers import (
    CONSTANT_MONETARY_POLICY_LENDING_DEPLOYER,
    ERC20_MOCK_DEPLOYER,
)
from tests.utils.protocols import Llamalend

DEBT_CEILING_MAX = 10**8 * 10**18  # TODO this has to go
STATEFUL_MAX_BORROWABLE_HAIRCUT = WAD - 10**15
LOAN_HEADROOM_SHARE = 16  # one created loan takes at most 1/16 of remaining headroom
MAX_COLLATERAL_RATIO = 200  # create_loan collateral up to 200x min_collateral
MAX_COLLATERAL_OVERSHOOT = (MAX_COLLATERAL_RATIO - 1) * WAD
NEAR_MIN_COLLATERAL_OVERSHOOT = WAD  # up to 2x min_collateral, kept common in the mix
# Min health margin (wei of borrowed token) for a loan (see min_loan_debt). Measured: create_loan
# reverts only below ~1 wei of margin (tmp_dust_margin_sweep.py), 10x for safety.
DUST_MARGIN_WEI = 10
# Lowest band price (wei) a stateful market keeps down to the stateful band depth below
# its initial price. AMM.get_xy_up steps the band price down by (A - 1) / A with floor
# division and divides by it, so health checks revert (division by zero) in bands where
# it reaches 0. Known protocol limitation, not fixed: needs very low price x A.
BAND_PRICE_FLOOR = 10**6
# MAX_TICKS bands for the position plus enough bands of slack for its top band to start
# this many times (in price) below a min_collateral loan: collateral overshoot up to
# MAX_COLLATERAL_RATIO, with a 2x margin for add_collateral and partial repays.
STATEFUL_DEPTH_PRICE_RATIO = 2 * MAX_COLLATERAL_RATIO
# The stateful oracle trend keeps the price within this factor of its initial value
# (a down trend reaches ~0.97**50 ~ 0.22x in a 50-step run). Loans placed after the
# oracle has fallen sit this much lower, so the band depth covers it too.
ORACLE_TREND_PRICE_RATIO = 8
# Admin share of interest stateful lend markets start with (lend markets default to 0)
STATEFUL_ADMIN_PERCENTAGE = WAD // 10
# Per-second rate stateful lend markets start with: 10% APR
STATEFUL_INITIAL_RATE = WAD // 10 // (365 * 86400)


As = integers(min_value=MIN_A, max_value=MAX_A)


def amm_fees_for_A(a: int):
    return integers(min_value=MIN_AMM_FEE, max_value=min(WAD * 4 // a, 10**17))


# Debt ceiling is a uint256 on-chain; generate as an integer
debt_ceilings = integers(min_value=0, max_value=DEBT_CEILING_MAX)
token_decimals = integers(min_value=2, max_value=18)
MIN_PRICE = 10**12
MAX_PRICE = 10**24
prices = integers(min_value=MIN_PRICE, max_value=MAX_PRICE)


def min_stateful_price(A: int) -> int:
    """Lowest initial price whose deep bands keep a band price >= BAND_PRICE_FLOOR."""
    log_step = math.log(A / (A - 1))
    depth = MAX_TICKS + math.ceil(
        math.log(STATEFUL_DEPTH_PRICE_RATIO * ORACLE_TREND_PRICE_RATIO) / log_step
    )
    return math.ceil(BAND_PRICE_FLOOR * math.exp(depth * log_step))


def stateful_prices(A: int) -> SearchStrategy[int]:
    """`prices`, with the lower bound raised for low A (min_stateful_price)."""
    return integers(
        min_value=min(max(MIN_PRICE, min_stateful_price(A)), MAX_PRICE),
        max_value=MAX_PRICE,
    )


# A simple strategy to initialize Llamalend using Hypothesis builds
protocols = builds(Llamalend, initial_price=prices)

# A simple strategy to deploy a collateral token with fuzzed decimals
collaterals = builds(ERC20_MOCK_DEPLOYER.deploy, token_decimals)


def token_amounts(
    decimal_places: int, min_value: int = 0, max_value: int = None
) -> SearchStrategy[int]:
    decs = decimals(
        min_value=min_value,
        max_value=max_value,
        allow_nan=False,
        allow_infinity=False,
        places=decimal_places,
    )

    def strip_point_to_int(d: Decimal) -> int:
        t = d.as_tuple()
        digits = "".join(map(str, t.digits)) or "0"
        zeros = "0" * max(t.exponent, 0)
        return int(digits + zeros)

    return decs.map(strip_point_to_int)


@composite
def discounts(draw):
    """Draw (loan_discount, liquidation_discount) with loan > liquidation."""
    liq = draw(integers(min_value=1, max_value=WAD - 2))
    loan = draw(
        integers(
            min_value=(liq + 1),
            max_value=WAD - 1,
        )
    )
    return loan, liq


@composite
def stateful_discounts(draw):
    """
    Draw realistic lending discounts for stateful tests.

    The broad `discounts()` strategy is still useful for unit fuzzing, but
    near-100% loan discounts make constructive stateful loan generation spend
    too much time proving that no borrowable debt exists.
    """
    liq = draw(integers(min_value=3 * 10**15, max_value=50 * 10**16))
    loan = draw(integers(min_value=liq + 5 * 10**15, max_value=liq + 3 * 10**16))
    return loan, liq


@composite
def mint_markets(
    draw,
    As=As,
    discounts=discounts(),
    debt_ceilings=debt_ceilings,
    initial_prices=prices,
):
    _A = draw(As)
    _fee = draw(amm_fees_for_A(_A))
    _loan_discount, _liq_discount = draw(discounts)
    _dc = draw(debt_ceilings)
    _price = draw(initial_prices)

    proto = Llamalend(initial_price=_price)

    _collateral = draw(collaterals)
    _dec = _collateral.decimals()

    market = proto.create_mint_market(
        collateral_token=_collateral,
        price_oracle=proto.price_oracle,
        monetary_policy=proto.mint_monetary_policy,
        A=_A,
        amm_fee=_fee,
        loan_discount=_loan_discount,
        liquidation_discount=_liq_discount,
        debt_ceiling=_dc,
    )

    note(
        "deployed mint market with "
        + f"A={_A}, fee={_fee}, loan_discount={_loan_discount}, liq_discount={_liq_discount}, debt_ceiling={_dc}"
        + f"; decimals={_dec}, price={_price}"
    )

    return market


@composite
def lend_markets(
    draw,
    As=As,
    discounts=stateful_discounts(),
    initial_prices=None,
):
    _A = draw(As)
    _fee = draw(amm_fees_for_A(_A))
    _loan_discount, _liq_discount = draw(discounts)
    # Default: price range depends on A, see min_stateful_price
    _price = draw(initial_prices if initial_prices is not None else stateful_prices(_A))

    proto = Llamalend(initial_price=_price, deploy_mint=False)

    _borrowed_token = draw(collaterals)
    _collateral_token = draw(collaterals)
    _seed_amount = 10**6 * 10 ** int(_borrowed_token.decimals())

    market = proto.create_lending_market(
        borrowed_token=_borrowed_token,
        collateral_token=_collateral_token,
        A=_A,
        fee=_fee,
        loan_discount=_loan_discount,
        liquidation_discount=_liq_discount,
        price_oracle=proto.price_oracle,
        min_borrow_rate=0,
        max_borrow_rate=MAX_UINT256,
        seed_amount=_seed_amount,
    )
    proto.configurator.set_borrow_cap(
        market["controller"], _seed_amount, sender=proto.admin
    )
    # Lend markets start at 0; 10% so admin fees accrue from the start
    proto.configurator.set_admin_percentage(
        market["controller"], STATEFUL_ADMIN_PERCENTAGE, sender=proto.admin
    )
    market["configurator"] = proto.configurator
    market["monetary_policy"] = CONSTANT_MONETARY_POLICY_LENDING_DEPLOYER.at(
        market["controller"].monetary_policy()
    )
    # Non-zero from the start, so loans accrue interest (and admin fees) without
    # waiting for a rate change
    market["monetary_policy"].set_rate(STATEFUL_INITIAL_RATE)
    market["controller"].save_rate()

    note(
        "deployed lend market with "
        + f"A={_A}, fee={_fee}, loan_discount={_loan_discount}, liq_discount={_liq_discount}"
        + f"; price={_price}, seed_amount={_seed_amount}, borrow_cap={_seed_amount}"
        + f", admin_percentage={STATEFUL_ADMIN_PERCENTAGE}"
        + f", rate={STATEFUL_INITIAL_RATE}"
    )

    return market


def min_loan_debt(controller) -> int:
    """
    Smallest debt a stateful loan may be created with or left with after a partial repay.

    A loan's health margin is ~debt * (loan_discount - liquidation_discount).
    Below ~1 wei, AMM rounding makes the health check revert as unhealthy even though
    min_collateral / max_borrowable accept the loan, so keep debt above that.
    """
    borrowed_token = ERC20_MOCK_DEPLOYER.at(controller.borrowed_token())
    discount_gap = int(controller.loan_discount()) - int(
        controller.liquidation_discount()
    )
    dust_floor = -(-DUST_MARGIN_WEI * WAD // discount_gap)  # ceil division
    return max(10 ** int(borrowed_token.decimals()), dust_floor)


DEAD_SHARES = 1000
REDEPOSIT_DEBT_MARGIN = 10**14  # 1e-14 relative safety margin of max_redeposit_debt


def y_effective(collateral: int, N: int, discount: int, A: int) -> int:
    """Python copy of Controller._get_y_effective (collateral at 18 decimals)."""
    sqrt_band_ratio = math.isqrt(10**36 * A // (A - 1))
    dead_discount = DEAD_SHARES * WAD // max(collateral // N, DEAD_SHARES)
    d_y = collateral * (WAD - min(discount + dead_discount, WAD)) // (sqrt_band_ratio * N)
    y = d_y
    for _ in range(1, N):
        d_y = d_y * (A - 1) // A
        y += d_y
    return y


def max_redeposit_debt(controller, amm, user: str) -> int:
    """
    Max debt the user's collateral can hold when the loan is redeposited (partial repay),
    or the current debt if the redeposit is not limited.

    Controller._calculate_debt_n1 computes, with n0 = active_band and
    r = y_eff * p_oracle_up(n0) // (D * BP + 1),
    n1 = n0 + min(floor(wad_ln(r) / L), 1024 - N), L = wad_ln(A / (A - 1)),
    and reverts unless p_oracle_up(n1) <= price_oracle. For n_t, the highest band
    below the oracle, n1 >= n_t holds iff r >= exp(k * L) with k = n_t - n0, i.e.
    D * BP + 1 <= y_eff * p_oracle_up(n0) / exp(k * L). Using p_oracle_up(n0) as the
    contract does matters: p_oracle_up(n_t) is rounded on its own, which is ~1 / price
    relative and large for low prices.
    """
    collateral, _x, debt, N = (int(v) for v in controller.user_state(user))
    ns = amm.read_user_tick_numbers(user)
    price_oracle = int(amm.price_oracle())
    # Underwater loans are not redeposited; loans below the oracle already fit
    if ns[0] <= amm.active_band_with_skip() or amm.p_oracle_up(ns[0]) <= price_oracle:
        return debt

    # The oracle is inside the loan's bands: its top band has to move down at least one band
    n_t = ns[0] + 1
    while amm.p_oracle_up(n_t) > price_oracle:
        n_t += 1
    n0 = int(amm.active_band())
    k = n_t - n0
    if k > 1024 - N:
        return 0  # n1 is capped above n_t: no debt can be redeposited

    A = int(amm.A())
    with localcontext() as ctx:
        ctx.prec = 60
        L = int((Decimal(A * WAD // (A - 1)) / WAD).ln() * WAD)
        r_min = int(((Decimal(k * L) / WAD).exp() * WAD).to_integral_value(ROUND_CEILING))

    collateral_precision = 10 ** (18 - int(ERC20_MOCK_DEPLOYER.at(controller.collateral_token()).decimals()))
    borrowed_precision = 10 ** (18 - int(ERC20_MOCK_DEPLOYER.at(controller.borrowed_token()).decimals()))
    discount = int(controller.loan_discount()) + int(controller.extra_health(user))
    y_eff = y_effective(collateral * collateral_precision, N, discount, A)
    max_debt = (y_eff * int(amm.p_oracle_up(n0)) // r_min - 1) // borrowed_precision
    # wad_ln is accurate to ~1 wei, so L * k is off by up to ~k wei (k <= 1024)
    max_debt -= max_debt // REDEPOSIT_DEBT_MARGIN + 1
    return max(min(max_debt, debt), 0)


@composite
def loan_amounts_for_create(draw, controller, N: int) -> tuple[int, int]:
    """
    Draw a (collateral, debt) pair valid for Controller.create_loan given N.

    Constructive: draw debt within the market headroom first, then derive
    collateral from Controller.min_collateral plus a drawn overshoot, so the
    pair is valid by construction regardless of price or token decimals.
    """
    min_debt = min_loan_debt(controller)

    available = int(controller.available_balance())
    try:
        cap_headroom = max(
            int(controller.borrow_cap()) - int(controller.total_debt()), 0
        )
    except Exception:
        cap_headroom = MAX_UINT256
    headroom = min(available, cap_headroom)
    assume(headroom >= min_debt)  # only fails once the market is drained

    max_debt = max(headroom // LOAN_HEADROOM_SHARE, min_debt)
    debt = draw(integers(min_value=min_debt, max_value=max_debt))

    min_coll = int(controller.min_collateral(debt, N))
    overshoot = draw(
        one_of(
            integers(min_value=0, max_value=NEAR_MIN_COLLATERAL_OVERSHOOT),
            integers(min_value=0, max_value=MAX_COLLATERAL_OVERSHOOT),
        )
    )
    collateral = min_coll * (WAD + overshoot) // WAD
    return collateral, debt


@composite
def loan_increments_for_borrow_more(
    draw,
    controller,
    user: str,
    N: int,
) -> tuple[int, int]:
    """
    Draw (d_collateral, d_debt) increments for a safe borrow_more call.
    """
    collateral_token = ERC20_MOCK_DEPLOYER.at(controller.collateral_token())
    token_decs = collateral_token.decimals()

    d_collateral = draw(token_amounts(token_decs, min_value=1, max_value=1_000_000))

    delta_cap = (
        int(controller.max_borrowable(d_collateral, N, user))
        * STATEFUL_MAX_BORROWABLE_HAIRCUT
        // WAD
    )
    available = int(controller.available_balance())
    try:
        cap_headroom = max(
            int(controller.borrow_cap()) - int(controller.total_debt()), 0
        )
    except Exception:
        cap_headroom = MAX_UINT256
    delta_cap = min(delta_cap, available, cap_headroom)
    assume(delta_cap > 0)
    borrowed_token = ERC20_MOCK_DEPLOYER.at(controller.borrowed_token())
    min_delta = max(10 ** int(borrowed_token.decimals()), delta_cap // 32)
    assume(delta_cap >= min_delta)
    d_debt = draw(integers(min_value=min_delta, max_value=delta_cap))

    return d_collateral, d_debt


ticks = integers(min_value=MIN_TICKS, max_value=MAX_TICKS)
