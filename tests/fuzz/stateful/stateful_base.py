import boa
from hypothesis import assume, event, note, target
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)
from hypothesis.strategies import data, integers, just, one_of, sampled_from

from tests.fuzz.strategies import ORACLE_TREND_PRICE_RATIO, lend_markets
from tests.utils import max_approve
from tests.utils.constants import MAX_UINT256, MIN_ASSETS, WAD
from tests.utils.deployers import ERC20_MOCK_DEPLOYER, LENDING_FACTORY_DEPLOYER

# Oracle trend -> (percent chance of an up move, max up move bps, max down move bps)
ORACLE_TRENDS = {
    "up": (80, 300, 100),
    "flat": (50, 100, 100),
    "down": (20, 100, 300),
}


class LlamalendStatefulBase(RuleBasedStateMachine):
    """
    Base state machine for Llamalend markets.

    Rules should call these wrappers instead of mutating controller state
    directly, so the on-chain state and the local model stay in sync.
    """

    # Drawn once per example; a subclass can pin it, e.g. just("down")
    oracle_trends = sampled_from(sorted(ORACLE_TRENDS))

    @initialize(market=lend_markets(), data=data())
    def initialize(self, market, data):
        self.initialize_market(market)
        self.initialize_vault(market)
        # Drawn through data: decorator arguments can't see a subclass override
        self.oracle_trend = data.draw(self.oracle_trends, label="oracle_trend")
        self.initial_oracle_price = int(self.price_oracle.price())
        note(f"oracle trend: {self.oracle_trend}")
        event("stateful:initialize")
        event(f"stateful:oracle_trend:{self.oracle_trend}")

    def initialize_market(self, market):
        self.controller = market["controller"]
        self.amm = market["amm"]
        self.price_oracle = market["price_oracle"]
        self.admin = market["admin"]
        self.configurator = market.get("configurator")
        self.monetary_policy = market.get("monetary_policy")
        self.borrowers = []
        self.seen_borrowers = set()
        self.next_borrower_id = 0
        self.target_amm_volume = 0
        self.target_max_active_band_move = 0
        self.target_max_oracle_jump_bps = 0
        self.max_dust = 0
        self.max_preview_gap = 0
        self.collateral_token = ERC20_MOCK_DEPLOYER.at(
            self.controller.collateral_token()
        )
        self.borrowed_token = ERC20_MOCK_DEPLOYER.at(self.controller.borrowed_token())
        self.borrowed_token.approve(self.controller.address, MAX_UINT256)

    def initialize_vault(self, market):
        self.vault = market["vault"]
        self.lenders = []
        self.seen_lenders = set()
        self.next_lender_id = 0
        assert self.vault.borrowed_token() == self.controller.borrowed_token()

    # ---------------- helpers ----------------

    def new_borrower(self, prefix: str = "borrower"):
        label = f"{prefix}_{self.next_borrower_id}"
        self.next_borrower_id += 1
        return label, boa.env.generate_address(label)

    def returning_borrowers(self):
        # Borrowers whose loan was closed (full repay or liquidation); sorted for deterministic replay
        return sorted(self.seen_borrowers - set(self.borrowers))

    def new_lender(self, prefix: str = "lender"):
        label = f"{prefix}_{self.next_lender_id}"
        self.next_lender_id += 1
        return label, boa.env.generate_address(label)

    def record_dust(self, action: str, dust: int):
        self.max_dust = max(self.max_dust, dust)
        if dust > 0:
            event(f"stateful:dust:{action}")

    def record_active_band_move(self, before: int, after: int):
        self.target_max_active_band_move = max(
            self.target_max_active_band_move, abs(after - before)
        )

    def record_oracle_jump(self, before: int, after: int):
        if before == 0:
            return
        jump_bps = abs(after - before) * 10_000 // before
        self.target_max_oracle_jump_bps = max(self.target_max_oracle_jump_bps, jump_bps)

    def record_amm_volume(self, i: int, amount: int):
        if i == 0:
            borrowed_decs = int(self.borrowed_token.decimals())
            self.target_amm_volume += amount * 10 ** (18 - borrowed_decs)
            return

        collateral_decs = int(self.collateral_token.decimals())
        price = int(self.amm.price_oracle())
        self.target_amm_volume += amount * 10 ** (18 - collateral_decs) * price // WAD

    def check_health_previews(self, borrower: str, previews: dict):
        # One unit of x_down moves health by ~1e18 // debt: that's the abs tolerance.
        # rel=1e-4 is inherited from the original suite (e161ee91) with no stated rationale
        debt = int(self.controller.debt(borrower))
        for full, preview in previews.items():
            gap = abs(int(self.controller.health(borrower, full)) - preview)
            # health + 1e18 = x_down * (1 - ld) / debt is ~1e18 for any healthy position,
            # so the gap is already ~ the relative error in x_down (scaled by 1e18).
            # Not gap / health: health is near 0 at the min_collateral edge, which would
            # amplify the same error without bound. The gap's only size-dependent part is
            # one unit of rounding (1e18 // debt, large for tiny loans); subtract it so
            # target() looks for real preview divergence
            excess_gap = max(0, gap - 10**18 // debt)
            self.max_preview_gap = max(self.max_preview_gap, excess_gap)
            assert gap <= max(1, 10**18 // debt, abs(preview) // 10_000)

    def check_partial_withdrawal(self, borrower: str, expected: int):
        # Partial liquidation withdraws a share of each band in place (no redeposit).
        # Per band, with u = r * (sh - ds), v = r * ds, r = (y + 1) / (total_shares + DEAD):
        # before - withdrawn = floor(u + v) - floor(v) = floor(u + frac(v)), while after
        # = floor(u + frac(v) * k) with k < 1 the borrower's share of the remainder left
        # in the band. So after <= before - withdrawn per band, and in token units too
        # (floor(x - y) <= floor(x) - floor(y)): any excess would come from band-mates
        credited = int(self.controller.user_state(borrower)[0])
        assert credited <= expected
        self.record_dust("liquidate", expected - credited)

    def check_redeposit(self, action: str, borrower: str, expected: int):
        # Collateral is (re)deposited into bands possibly shared with other users;
        # shares round down, so the borrower may lose dust but must never be
        # credited more than expected (that would come from band-mates)
        credited = int(self.controller.user_state(borrower)[0])
        assert credited <= expected
        self.record_dust(action, expected - credited)

    # ---------------- borrower actions ----------------

    def create_loan(self, borrower: str, collateral: int, debt: int, N: int):
        boa.deal(self.collateral_token, borrower, collateral)
        previews = {
            full: int(
                self.controller.create_loan_health_preview(
                    collateral, debt, N, borrower, full
                )
            )
            for full in (False, True)
        }
        with boa.env.prank(borrower):
            self.collateral_token.approve(self.controller.address, MAX_UINT256)
            self.controller.create_loan(collateral, debt, N)

        if borrower not in self.borrowers:
            self.borrowers.append(borrower)
        self.seen_borrowers.add(borrower)

        self.check_redeposit("create_loan", borrower, collateral)
        self.check_health_previews(borrower, previews)

    def borrow_more(self, borrower: str, d_collateral: int, d_debt: int):
        boa.deal(self.collateral_token, borrower, d_collateral)
        collateral_before = int(self.controller.user_state(borrower)[0])
        previews = {
            full: int(
                self.controller.borrow_more_health_preview(
                    d_collateral, d_debt, borrower, full
                )
            )
            for full in (False, True)
        }
        with boa.env.prank(borrower):
            self.collateral_token.approve(self.controller.address, MAX_UINT256)
            self.controller.borrow_more(d_collateral, d_debt)

        self.check_redeposit("borrow_more", borrower, collateral_before + d_collateral)
        self.check_health_previews(borrower, previews)

    def add_collateral(self, borrower: str, d_collateral: int):
        boa.deal(self.collateral_token, borrower, d_collateral)
        collateral_before = int(self.controller.user_state(borrower)[0])
        previews = {
            full: int(
                self.controller.add_collateral_health_preview(
                    d_collateral, borrower, full
                )
            )
            for full in (False, True)
        }
        with boa.env.prank(borrower):
            self.collateral_token.approve(self.controller.address, MAX_UINT256)
            self.controller.add_collateral(d_collateral, borrower)

        self.check_redeposit("add_collateral", borrower, collateral_before + d_collateral)
        self.check_health_previews(borrower, previews)

    def remove_collateral(self, borrower: str, d_collateral: int):
        collateral_before = int(self.controller.user_state(borrower)[0])
        previews = {
            full: int(
                self.controller.remove_collateral_health_preview(
                    d_collateral, borrower, full
                )
            )
            for full in (False, True)
        }
        with boa.env.prank(borrower):
            self.controller.remove_collateral(d_collateral)

        self.check_redeposit(
            "remove_collateral", borrower, collateral_before - d_collateral
        )
        self.check_health_previews(borrower, previews)

    def repay(self, borrower: str, repay_amount: int):
        # Borrowed tokens already in the AMM (soft liquidation) count toward the repayment
        debt = int(self.controller.debt(borrower))
        amm_borrowed = int(self.amm.get_sum_xy(borrower)[0])
        closes = min(repay_amount, debt) + amm_borrowed >= debt

        # Preview only for partial repays: the loan stays open and the preview's
        # "debt > d_debt" requirement holds
        previews = {}
        collateral_before = int(self.controller.user_state(borrower)[0])
        if not closes:
            previews = {
                full: int(
                    self.controller.repay_health_preview(
                        0, repay_amount, borrower, False, full
                    )
                )
                for full in (False, True)
            }

        boa.deal(self.borrowed_token, borrower, repay_amount)
        with boa.env.prank(borrower):
            self.borrowed_token.approve(self.controller.address, MAX_UINT256)
            self.controller.repay(repay_amount)

        if closes:
            self.borrowers.remove(borrower)
        else:
            # A partial repay keeps the collateral amount (redeposited or left in place)
            self.check_redeposit("repay", borrower, collateral_before)
            self.check_health_previews(borrower, previews)

    # ---------------- liquidator actions ----------------

    def liquidate_borrower(self, borrower: str, frac: int = WAD, *callback):
        # The controller rounds the liquidated debt up, so a partial liquidation can still close a dust loan
        debt = int(self.controller.debt(borrower))
        closes = debt - (debt * frac + WAD - 1) // WAD == 0

        # Preview only for liquidations that leave the loan open (it requires frac < WAD);
        # the caller decides which liquidation discount applies
        previews = {}
        collateral_before = int(self.controller.user_state(borrower)[0])
        if not closes:
            previews = {
                full: int(
                    self.controller.liquidate_health_preview(
                        borrower, boa.env.eoa, frac, full
                    )
                )
                for full in (False, True)
            }

        # Every liquidation path moves exactly the withdrawn collateral out of the AMM
        amm_collateral_before = int(self.collateral_token.balanceOf(self.amm))
        self.controller.liquidate(borrower, 0, frac, *callback)
        taken = amm_collateral_before - int(self.collateral_token.balanceOf(self.amm))

        if closes:
            self.borrowers.remove(borrower)
        else:
            self.check_partial_withdrawal(borrower, collateral_before - taken)
            self.check_health_previews(borrower, previews)
        return closes

    # ---------------- admin actions ----------------

    def set_borrow_cap(self, borrow_cap: int):
        assert self.configurator is not None
        self.configurator.set_borrow_cap(self.controller, borrow_cap, sender=self.admin)

    def set_rate(self, rate: int):
        assert self.monetary_policy is not None
        self.monetary_policy.set_rate(rate)

    def set_admin_percentage(self, admin_percentage: int):
        assert self.configurator is not None
        self.configurator.set_admin_percentage(
            self.controller, admin_percentage, sender=self.admin
        )

    def collect_fees(self) -> int:
        pending = int(self.controller.admin_fees())
        available = int(self.controller.available_balance())

        # Fees can only be paid out of the available balance; the rest waits in the vault
        if pending > available:
            with boa.reverts("Available balance exceeded"):
                self.controller.collect_fees()
            return 0

        fee_receiver = LENDING_FACTORY_DEPLOYER.at(self.controller.factory()).fee_receiver(
            self.controller
        )
        receiver_before = int(self.borrowed_token.balanceOf(fee_receiver))
        controller_before = int(self.borrowed_token.balanceOf(self.controller))
        total_debt = int(self.controller.total_debt())
        total_assets = int(self.vault.totalAssets())
        collected = int(self.controller.eval("core.collected"))

        amount = int(self.controller.collect_fees())

        assert amount == pending
        assert self.controller.admin_fees() == 0
        assert self.controller.eval("core.collected") == collected + amount
        assert self.controller.available_balance() == available - amount
        assert self.borrowed_token.balanceOf(fee_receiver) == receiver_before + amount
        assert self.borrowed_token.balanceOf(self.controller) == controller_before - amount
        # Collecting only settles fees: debt and lenders' assets don't move
        assert self.controller.total_debt() == total_debt
        assert self.vault.totalAssets() == total_assets
        return amount

    # ---------------- vault actions ----------------

    def lenders_allowed_to_withdraw(self):
        return [lender for lender in self.lenders if self.vault.maxWithdraw(lender) > 0]

    def withdraw_amounts(self, lender: str):
        max_withdraw = int(self.vault.maxWithdraw(lender))
        total_assets = int(self.vault.totalAssets())
        assume(max_withdraw > 0)

        strategies = []
        partial_max = min(max_withdraw, max(total_assets - MIN_ASSETS, 0))
        if partial_max > 0:
            strategies.append(integers(min_value=1, max_value=partial_max))
        if max_withdraw == total_assets:
            strategies.append(just(max_withdraw))

        assume(len(strategies) > 0)
        if len(strategies) == 1:
            return strategies[0]
        return one_of(*strategies)

    def min_vault_deposit(self) -> int:
        current_assets = int(self.vault.totalAssets())
        if current_assets >= MIN_ASSETS:
            return 1
        return MIN_ASSETS - current_assets

    def deposit_to_vault(self, lender: str, amount: int):
        boa.deal(self.borrowed_token, lender, amount)
        with boa.env.prank(lender):
            max_approve(self.borrowed_token, self.vault.address)
            self.vault.deposit(amount, lender)

        if self.vault.balanceOf(lender) > 0 and lender not in self.lenders:
            self.lenders.append(lender)
        self.seen_lenders.add(lender)

    def mint_vault_shares(self, lender: str, shares: int):
        assets = self.vault.previewMint(shares)
        boa.deal(self.borrowed_token, lender, assets)
        with boa.env.prank(lender):
            max_approve(self.borrowed_token, self.vault.address)
            self.vault.mint(shares, lender)

        if self.vault.balanceOf(lender) > 0 and lender not in self.lenders:
            self.lenders.append(lender)
        self.seen_lenders.add(lender)

    def withdraw_from_vault(self, lender: str, amount: int):
        self.vault.withdraw(amount, lender, sender=lender)
        if self.vault.balanceOf(lender) == 0 and lender in self.lenders:
            self.lenders.remove(lender)

    def redeem_vault_shares(self, lender: str, shares: int):
        self.vault.redeem(shares, lender, sender=lender)
        if self.vault.balanceOf(lender) == 0 and lender in self.lenders:
            self.lenders.remove(lender)

    # ---------------- rules ----------------

    # From 1 s up to a year: at the max rate (100% APR) long steps accrue enough
    # interest to move health, short ones test rounding of a barely moved rate_mul
    @rule(seconds=integers(min_value=1, max_value=365 * 86400))
    def time_forward(self, seconds):
        note(f"[TIME FORWARD] {seconds} s")
        event("stateful:time_forward")
        if seconds > 30 * 86400:
            event("stateful:time_forward:over_30_days")
        before = {u: self.controller.debt(u) for u in self.borrowers}

        boa.env.time_travel(seconds)
        self.controller.save_rate()

        for u, d0 in before.items():
            assert self.controller.debt(u) >= d0

    @rule(rate=integers(min_value=0, max_value=10**18 // (365 * 86400)))
    def change_rate(self, rate):
        # Markets start at 10% APR; this moves it anywhere from 0 to 100% APR,
        # and time_forward then accrues it
        note("[CHANGE RATE]")
        self.set_rate(rate)
        self.controller.save_rate()
        event("stateful:rate_change")
        if rate == 0:
            event("stateful:rate_change:zero")

    @rule(data=data())
    def oracle_trend_move(self, data):
        # Small oracle step along the run's trend, kept within ORACLE_TREND_PRICE_RATIO
        # of the initial price (the band depth of stateful markets covers that range)
        note("[ORACLE TREND MOVE]")
        up_pct, max_up_bps, max_down_bps = ORACLE_TRENDS[self.oracle_trend]
        up = data.draw(integers(min_value=0, max_value=99), label="oracle_move_roll") < up_pct
        bps = data.draw(
            integers(min_value=0, max_value=max_up_bps if up else max_down_bps),
            label="oracle_move_bps",
        )

        before = int(self.price_oracle.price())
        after = before * (10_000 + bps if up else 10_000 - bps) // 10_000
        low = self.initial_oracle_price // ORACLE_TREND_PRICE_RATIO
        high = self.initial_oracle_price * ORACLE_TREND_PRICE_RATIO
        clamped = min(max(after, low), high)

        with boa.env.prank(self.admin):
            self.price_oracle.set_price(clamped)
        self.record_oracle_jump(before, clamped)

        direction = "up" if up else "down"
        note(f"oracle move: {direction} {bps} bps, {before} -> {clamped}")
        event(f"stateful:oracle_move:{self.oracle_trend}:{direction}")
        if clamped != after:
            event("stateful:oracle_move:at_bound")

    @rule(admin_percentage=integers(min_value=0, max_value=WAD))
    def change_admin_percentage(self, admin_percentage):
        # Markets start at 10%; the configurator settles accrued interest before switching
        note(f"[CHANGE ADMIN PERCENTAGE] {admin_percentage}")
        self.set_admin_percentage(admin_percentage)
        event("stateful:admin_percentage_change")

    @rule()
    def collect_fees_rule(self):
        note("[COLLECT FEES]")
        pending = int(self.controller.admin_fees())
        available = int(self.controller.available_balance())
        amount = self.collect_fees()
        note(f"collect fees: pending={pending}, available={available}, collected={amount}")
        if pending > available:
            event("stateful:collect_fees:blocked")
        elif amount == 0:
            event("stateful:collect_fees:zero")
        else:
            event("stateful:collect_fees")

    @rule(multiplier_bps=integers(min_value=0, max_value=20_000))
    def change_borrow_cap(self, multiplier_bps):
        # Caps from 0 to 2x the market size, including below total debt (borrowing blocked)
        note("[CHANGE BORROW CAP]")
        total_debt = int(self.controller.total_debt())
        available = int(self.controller.available_balance())
        cap = (total_debt + available) * multiplier_bps // 10_000
        self.set_borrow_cap(cap)
        assert self.controller.borrow_cap() == cap
        event("stateful:borrow_cap_change")
        if cap < total_debt:
            event("stateful:borrow_cap_change:below_debt")

    # ---------------- invariants ----------------

    @invariant()
    def open_borrowers_invariant(self):
        n = self.controller.n_loans()
        onchain_borrowers = [self.controller.loans(i) for i in range(n)]
        assert set(onchain_borrowers) == set(self.borrowers)
        assert len(onchain_borrowers) == len(self.borrowers)
        assert len(self.borrowers) == len(set(self.borrowers))
        for borrower in self.borrowers:
            assert self.controller.loan_exists(borrower)

    @invariant()
    def lenders_invariant(self):
        assert len(self.lenders) == len(set(self.lenders))
        for lender in self.lenders:
            assert self.vault.balanceOf(lender) > 0
        for lender in self.seen_lenders:
            assert (self.vault.balanceOf(lender) > 0) == (lender in self.lenders)

    @invariant()
    def controller_backing_invariant(self):
        # Virtual available balance must track the borrowed tokens actually held
        assert self.borrowed_token.balanceOf(self.controller) == (
            self.controller.available_balance()
        )

    @invariant()
    def total_debt_invariant(self):
        # debt() rounds up and total_debt() rounds down, so the total may only be under-reported
        summed = sum(int(self.controller.debt(b)) for b in self.borrowers)
        assert self.controller.total_debt() <= summed

    @invariant()
    def amm_backing_invariant(self):
        # The AMM must hold enough tokens to cover every position's share
        positions = [self.controller.user_state(b) for b in self.borrowers]
        assert self.collateral_token.balanceOf(self.amm) >= sum(p[0] for p in positions)
        assert self.borrowed_token.balanceOf(self.amm) >= sum(p[1] for p in positions)

    @invariant()
    def amm_bands_backing_invariant(self):
        # The AMM must hold enough tokens to cover every band; bands outside
        # min_band..max_band are empty
        x_sum = 0
        y_sum = 0
        for n in range(int(self.amm.min_band()), int(self.amm.max_band()) + 1):
            x_sum += int(self.amm.bands_x(n))
            y_sum += int(self.amm.bands_y(n))
        borrowed_precision = 10 ** (18 - int(self.borrowed_token.decimals()))
        collateral_precision = 10 ** (18 - int(self.collateral_token.decimals()))
        assert self.borrowed_token.balanceOf(self.amm) * borrowed_precision >= x_sum
        assert self.collateral_token.balanceOf(self.amm) * collateral_precision >= y_sum

    def teardown(self):
        # Steer the search towards the largest rounding loss and preview mismatch
        target(getattr(self, "max_dust", 0), label="max_dust")
        target(getattr(self, "max_preview_gap", 0), label="max_preview_gap")
        super().teardown()


TestBase = LlamalendStatefulBase.TestCase
