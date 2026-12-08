import boa
from hypothesis import assume, event, note, target
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from hypothesis.strategies import integers, just, one_of

from tests.fuzz.strategies import lend_markets
from tests.utils import max_approve
from tests.utils.constants import MAX_UINT256, MIN_ASSETS, WAD
from tests.utils.deployers import ERC20_MOCK_DEPLOYER


class LlamalendStatefulBase(RuleBasedStateMachine):
    """
    Base state machine for Llamalend markets.

    Rules should call these wrappers instead of mutating controller state
    directly, so the on-chain state and the local model stay in sync.
    """

    @initialize(market=lend_markets())
    def initialize(self, market):
        self.initialize_market(market)
        self.initialize_vault(market)
        event("stateful:initialize")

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

    # ---------------- controller actions ----------------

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

        # Depositing into shared bands never credits more than was deposited
        credited = int(self.controller.user_state(borrower)[0])
        assert credited <= collateral
        self.record_dust("create_loan", collateral - credited)

        self.check_health_previews(borrower, previews)

    def record_dust(self, action: str, dust: int):
        self.max_dust = max(self.max_dust, dust)
        if dust > 0:
            event(f"stateful:dust:{action}")

    def check_health_previews(self, borrower: str, previews: dict):
        # One unit of x_down moves health by ~1e18 // debt: that's the abs tolerance.
        # rel=1e-4 is inherited from the original suite (e161ee91) with no stated rationale
        debt = int(self.controller.debt(borrower))
        for full, preview in previews.items():
            gap = abs(int(self.controller.health(borrower, full)) - preview)
            # The raw gap scales with 1 / debt (1 unit of x_down is 1e12 at debt=1e6, 1 at
            # debt=1e18), so its max would just steer target() towards tiny loans.
            # Record it in units of x_down instead: 0-1 is plain rounding, ~N is per-band
            # share rounding, far more is real preview divergence. Approximate for
            # full=True, whose price-premium term doesn't scale with 1 / debt
            self.max_preview_gap = max(self.max_preview_gap, gap * debt // 10**18)
            assert gap <= max(1, 10**18 // debt, abs(preview) // 10_000)

    def repay(self, borrower: str, repay_amount: int):
        # Borrowed tokens already in the AMM (soft liquidation) count toward the repayment
        debt = int(self.controller.debt(borrower))
        amm_borrowed = int(self.amm.get_sum_xy(borrower)[0])
        closes = min(repay_amount, debt) + amm_borrowed >= debt

        boa.deal(self.borrowed_token, borrower, repay_amount)
        with boa.env.prank(borrower):
            self.borrowed_token.approve(self.controller.address, MAX_UINT256)
            self.controller.repay(repay_amount)

        if closes:
            self.borrowers.remove(borrower)

    def liquidate_borrower(self, borrower: str, frac: int = WAD, *callback):
        # The controller rounds the liquidated debt up, so a partial liquidation can still close a dust loan
        debt = int(self.controller.debt(borrower))
        closes = debt - (debt * frac + WAD - 1) // WAD == 0

        self.controller.liquidate(borrower, 0, frac, *callback)

        if closes:
            self.borrowers.remove(borrower)
        return closes

    def borrow_more(self, borrower: str, d_collateral: int, d_debt: int):
        boa.deal(self.collateral_token, borrower, d_collateral)
        with boa.env.prank(borrower):
            self.collateral_token.approve(self.controller.address, MAX_UINT256)
            self.controller.borrow_more(d_collateral, d_debt)

    def add_collateral(self, borrower: str, d_collateral: int):
        boa.deal(self.collateral_token, borrower, d_collateral)
        with boa.env.prank(borrower):
            self.collateral_token.approve(self.controller.address, MAX_UINT256)
            self.controller.add_collateral(d_collateral, borrower)

    def remove_collateral(self, borrower: str, d_collateral: int):
        with boa.env.prank(borrower):
            self.controller.remove_collateral(d_collateral)

    def set_borrow_cap(self, borrow_cap: int):
        assert self.configurator is not None
        self.configurator.set_borrow_cap(self.controller, borrow_cap, sender=self.admin)

    def set_rate(self, rate: int):
        assert self.monetary_policy is not None
        self.monetary_policy.set_rate(rate)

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

    def liquidate_unhealthy_borrowers(self):
        positions = self.controller.users_to_liquidate(0, len(self.borrowers))
        if len(positions) == 0:
            event("stateful:liquidate:none")
            return

        note("[HARD LIQUIDATE]")
        event("stateful:liquidate")
        for pos in positions:
            note(
                f"liquidating borrower {pos.user} with health {self.controller.health(pos.user, True)}"
            )
            required = self.controller.tokens_to_liquidate(pos.user, WAD)
            if required > 0:
                boa.deal(self.borrowed_token, boa.env.eoa, required)
            self.liquidate_borrower(pos.user)

        assert len(self.controller.users_to_liquidate(0, len(self.borrowers))) == 0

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

    # ---------------- local model helpers ----------------

    def open_borrowers(self):
        n = self.controller.n_loans()
        return [self.controller.loans(i) for i in range(n)]

    # ---------------- invariants ----------------

    @rule()
    def time_forward(self):
        event("stateful:time_forward")
        before = {u: self.controller.debt(u) for u in self.borrowers}

        boa.env.time_travel(3600)
        self.controller.save_rate()

        for u, d0 in before.items():
            assert self.controller.debt(u) >= d0

    @invariant()
    def open_borrowers_invariant(self):
        onchain_borrowers = self.open_borrowers()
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

    def teardown(self):
        # Steer the search towards the largest rounding loss and preview mismatch
        target(getattr(self, "max_dust", 0), label="max_dust")
        target(getattr(self, "max_preview_gap", 0), label="max_preview_gap")
        super().teardown()

    @precondition(lambda self: len(self.borrowers) > 0)
    @rule()
    def liquidate(self):
        self.liquidate_unhealthy_borrowers()


TestBase = LlamalendStatefulBase.TestCase
