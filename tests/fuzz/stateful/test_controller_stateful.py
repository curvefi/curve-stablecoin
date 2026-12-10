import boa
from hypothesis import assume, event, note
from hypothesis.stateful import precondition, rule
from hypothesis.strategies import (
    data,
    integers,
    just,
    one_of,
    sampled_from,
)

from tests.fuzz.stateful.stateful_base import LlamalendStatefulBase
from tests.fuzz.strategies import (
    MAX_COLLATERAL_RATIO,
    REDEPOSIT_DEBT_MARGIN,
    loan_amounts_for_create,
    loan_increments_for_borrow_more,
    max_redeposit_debt,
    min_loan_debt,
    ticks,
)
from tests.utils.constants import MAX_UINT256, WAD

partial_frac = integers(min_value=1, max_value=WAD - 1)


class CreateLoanStateful(LlamalendStatefulBase):
    @rule(N=ticks, data=data())
    def create_loan_rule(self, N, data):
        note("[CREATE LOAN]")
        borrower_label, borrower = self.new_borrower("borrower")

        collateral, debt = data.draw(
            loan_amounts_for_create(self.controller, N),
            label=f"loan_amounts_for_create({borrower_label})",
        )

        note(
            f"creating loan: N={N}, borrower={borrower_label}, collateral={collateral}, debt={debt}, "
            f"collat_decs={self.collateral_token.decimals()}, loan_discount={self.controller.loan_discount()}"
        )
        event("stateful:create_loan:new")
        self.create_loan(borrower, collateral, debt, N)

    # Re-decorated: an override without @rule would drop the rule
    @rule(data=data())
    def oracle_trend_move(self, data):
        # Without trades, oracle moves are the only way a loan becomes unhealthy:
        # liquidate it right away, as a liquidator would
        super().oracle_trend_move(data)
        self.liquidate_unhealthy_borrowers(data)

    def liquidate_unhealthy_borrowers(self, data):
        positions = self.controller.users_to_liquidate(0, len(self.borrowers))
        if len(positions) == 0:
            event("stateful:liquidate:none")
            return

        note("[HARD LIQUIDATE]")
        event("stateful:liquidate")
        partial = set()
        for pos in positions:
            # Full liquidation is more likely; the roll shrinks towards it
            full = data.draw(integers(min_value=0, max_value=3), label="liquidation_roll") < 3
            frac = WAD if full else data.draw(partial_frac, label="liquidation_frac")
            note(
                f"liquidating borrower {pos.user} with health "
                f"{self.controller.health(pos.user, True)}, frac={frac}"
            )
            required = self.controller.tokens_to_liquidate(pos.user, frac)
            if required > 0:
                boa.deal(self.borrowed_token, boa.env.eoa, required)
            if not self.liquidate_borrower(pos.user, frac):
                partial.add(pos.user)
            event(f"stateful:liquidate:{'full' if full else 'partial'}")

        # Only a partially liquidated loan may still be unhealthy
        remaining = {p.user for p in self.controller.users_to_liquidate(0, len(self.borrowers))}
        assert remaining <= partial


class CreateRepayStateful(CreateLoanStateful):
    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def repay_rule(self, data):
        note("[REPAY]")
        borrower = data.draw(sampled_from(self.borrowers), label="repay_borrower")

        debt = int(self.controller.debt(borrower))
        assume(debt > 0)
        # A partial repay leaves at least min_loan_debt; full repay is explicit,
        # since integers(1, debt) almost never hits debt exactly. If the oracle is
        # inside the loan's bands, the redeposit must start below it, which caps
        # the remaining debt at max_redeposit_debt
        max_debt = max_redeposit_debt(self.controller, self.amm, borrower)
        if max_debt < debt:
            event("stateful:repay:oracle_inside_bands")
            self.check_max_redeposit_debt(borrower, max_debt)
        min_partial = debt - max_debt if max_debt < debt else 1
        max_partial = debt - min_loan_debt(self.controller)
        if max_partial >= min_partial:
            amounts = one_of(
                just(debt),
                just(min_partial),
                integers(min_value=min_partial, max_value=max_partial),
            )
        else:
            amounts = just(debt)
        repay_amount = data.draw(amounts, label="repay_amount")

        self.repay(borrower, repay_amount)
        event("stateful:repay")
        if repay_amount == debt:
            event("stateful:repay:full")
        else:
            event("stateful:repay:partial")
        note(
            f"repay: borrower={borrower}, debt_before={debt}, repay_amount={repay_amount}"
        )

    def check_max_redeposit_debt(self, borrower: str, max_debt: int):
        # The closed form must match Controller._calculate_debt_n1 within its safety
        # margin: max_debt fits below the oracle, twice the margin more does not
        collateral, _x, _debt, N = self.controller.user_state(borrower)
        if max_debt > 0:
            self.controller.calculate_debt_n1(collateral, max_debt, N, borrower)
        with boa.reverts("Debt too high"):
            self.controller.calculate_debt_n1(
                collateral,
                max_debt + 2 * (max_debt // REDEPOSIT_DEBT_MARGIN + 1),
                N,
                borrower,
            )


class CreateLoanAgainStateful(CreateRepayStateful):
    @precondition(lambda self: len(self.returning_borrowers()) > 0)
    @rule(N=ticks, data=data())
    def create_loan_again_rule(self, N, data):
        note("[CREATE LOAN AGAIN]")
        borrower = data.draw(
            sampled_from(self.returning_borrowers()), label="returning_borrower"
        )

        collateral, debt = data.draw(
            loan_amounts_for_create(self.controller, N),
            label=f"loan_amounts_for_create(returning:{borrower})",
        )

        note(
            f"creating loan again: N={N}, borrower={borrower}, collateral={collateral}, debt={debt}, "
            f"collat_decs={self.collateral_token.decimals()}, loan_discount={self.controller.loan_discount()}"
        )
        event("stateful:create_loan:returning")
        self.create_loan(borrower, collateral, debt, N)


class BorrowMoreStateful(CreateLoanAgainStateful):
    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def borrow_more_rule(self, data):
        note("[BORROW MORE]")
        borrower = data.draw(sampled_from(self.borrowers), label="borrow_more_borrower")
        assume(self.controller.health(borrower, False) > 0)

        _collateral, _x, _debt, N = self.controller.user_state(borrower)
        d_collateral, d_debt = data.draw(
            loan_increments_for_borrow_more(self.controller, borrower, N),
            label="borrow_more_increments",
        )

        self.borrow_more(borrower, d_collateral, d_debt)
        event("stateful:borrow_more")


class AddCollateralStateful(BorrowMoreStateful):
    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def add_collateral_rule(self, data):
        note("[ADD COLLATERAL]")
        borrower = data.draw(
            sampled_from(self.borrowers), label="add_collateral_borrower"
        )

        collateral, _x, debt, N = self.controller.user_state(borrower)
        # Total collateral stays within the create_loan cap (MAX_COLLATERAL_RATIO x
        # min_collateral), which the band-depth floor (STATEFUL_DEPTH_PRICE_RATIO) covers
        min_coll = self.controller.min_collateral(debt, N, borrower)
        max_add = MAX_COLLATERAL_RATIO * min_coll - collateral
        if max_add <= 0:
            event("stateful:add_collateral:at_cap")
            return

        # If the oracle is inside the loan's bands, the redeposit needs at least
        # min_collateral (conservative) for the loan to start below it
        min_add = max(min_coll - collateral, 1)
        if min_add > 1:
            event("stateful:add_collateral:oracle_inside_bands")

        # Adding exactly up to the cap is explicit, since integers() rarely hits the max
        d_collateral = data.draw(
            one_of(just(max_add), integers(min_value=min_add, max_value=max_add)),
            label="add_collateral_amount",
        )

        note(
            f"add collateral: borrower={borrower}, collateral={collateral}, "
            f"min_collateral={min_coll}, debt={debt}, N={N}, d_collateral={d_collateral}"
        )
        self.add_collateral(borrower, d_collateral)
        event("stateful:add_collateral")


class ControllerStateful(AddCollateralStateful):
    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def remove_collateral_rule(self, data):
        note("[REMOVE COLLATERAL]")
        borrower = data.draw(
            sampled_from(self.borrowers), label="remove_collateral_borrower"
        )

        collateral, _x, debt, N = self.controller.user_state(borrower)
        min_coll = self.controller.min_collateral(debt, N, borrower)
        if collateral <= min_coll:
            event("stateful:remove_collateral:none")
            return
        removable = collateral - min_coll

        # Removing exactly down to min_collateral is explicit, since integers() rarely hits the max
        d_collateral = data.draw(
            one_of(just(removable), integers(min_value=1, max_value=removable)),
            label="remove_collateral_amount",
        )

        note(
            f"remove collateral: borrower={borrower}, collateral={collateral}, "
            f"min_collateral={min_coll}, debt={debt}, N={N}, d_collateral={d_collateral}"
        )
        self.remove_collateral(borrower, d_collateral)
        event("stateful:remove_collateral")

    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def self_liquidation_rule(self, data):
        # The borrower is approved for its own loan: no health check, and
        # health_limit = 0 (f_remove = frac), so healthy loans can be liquidated too
        note("[SELF LIQUIDATION]")
        borrower = data.draw(sampled_from(self.borrowers), label="self_liquidation_borrower")
        healthy = self.controller.health(borrower, True) >= 0

        # Full liquidation is more likely; the roll shrinks towards it
        full = data.draw(integers(min_value=0, max_value=3), label="self_liquidation_roll") < 3
        frac = WAD if full else data.draw(partial_frac, label="self_liquidation_frac")
        note(f"self-liquidating {borrower}: healthy={healthy}, frac={frac}")

        required = int(self.controller.tokens_to_liquidate(borrower, frac, sender=borrower))
        if required > 0:
            boa.deal(self.borrowed_token, borrower, required)
        with boa.env.prank(borrower):
            self.borrowed_token.approve(self.controller.address, MAX_UINT256)
            closes = self.liquidate_borrower(borrower, frac)

        assert closes == (not self.controller.loan_exists(borrower))
        event(f"stateful:liquidate:self:{'full' if full else 'partial'}")
        event(f"stateful:liquidate:self:{'healthy' if healthy else 'unhealthy'}")


TestCreateLoan = CreateLoanStateful.TestCase
TestCreateRepay = CreateRepayStateful.TestCase
TestCreateLoanAgain = CreateLoanAgainStateful.TestCase
TestBorrowMore = BorrowMoreStateful.TestCase
TestAddCollateral = AddCollateralStateful.TestCase
TestControllerStateful = ControllerStateful.TestCase
