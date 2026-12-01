import boa
import pytest
from hypothesis import assume, event, note
from hypothesis.stateful import invariant, precondition, rule
from hypothesis.strategies import data, integers, sampled_from

from tests.fuzz.stateful.test_controller_stateful import ControllerStateful
from tests.fuzz.strategies import (
    loan_amounts_for_create,
    loan_increments_for_borrow_more,
    min_loan_debt,
    ticks,
    token_amounts,
)


class HealthPreviewStateful(ControllerStateful):
    """
    Focused controller suite that treats public health preview methods as oracles.
    """

    def assert_health_matches_preview(self, borrower: str, preview: int, full: bool):
        debt = self.controller.debt(borrower)
        if debt == 0:
            return

        actual = self.controller.health(borrower, full)
        assert actual == pytest.approx(preview, rel=1e-4, abs=max(1, 10**18 // debt))

    @rule(N=ticks, data=data())
    def create_loan_with_health_preview(self, N, data):
        note("[CREATE LOAN HEALTH PREVIEW]")
        borrower_label = f"health_preview_borrower_{len(self.borrowers)}"
        borrower = boa.env.generate_address(borrower_label)
        collateral, debt = data.draw(
            loan_amounts_for_create(self.controller, N),
            label=f"health_preview_loan_amounts({borrower_label})",
        )

        preview = self.controller.create_loan_health_preview(
            collateral, debt, N, borrower, False
        )
        preview_full = self.controller.create_loan_health_preview(
            collateral, debt, N, borrower, True
        )
        self.create_loan(borrower, collateral, debt, N)

        self.assert_health_matches_preview(borrower, preview, False)
        self.assert_health_matches_preview(borrower, preview_full, True)
        event("stateful:health_preview:create_loan")

    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def repay_with_health_preview(self, data):
        note("[REPAY HEALTH PREVIEW]")
        borrower = data.draw(
            sampled_from(self.borrowers), label="health_preview_repay_borrower"
        )
        debt = int(self.controller.debt(borrower))
        # Partial repay only, leaving at least min_loan_debt
        max_partial = debt - min_loan_debt(self.controller)
        assume(max_partial >= 1)

        repay_amount = data.draw(
            integers(min_value=1, max_value=max_partial),
            label="health_preview_repay_amount",
        )
        preview = self.controller.repay_health_preview(
            0, repay_amount, borrower, False, False
        )
        preview_full = self.controller.repay_health_preview(
            0, repay_amount, borrower, False, True
        )

        self.repay(borrower, repay_amount)
        self.assert_health_matches_preview(borrower, preview, False)
        self.assert_health_matches_preview(borrower, preview_full, True)
        event("stateful:health_preview:repay")

    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def add_collateral_with_health_preview(self, data):
        note("[ADD COLLATERAL HEALTH PREVIEW]")
        borrower = data.draw(
            sampled_from(self.borrowers), label="health_preview_add_borrower"
        )
        decimals = int(self.collateral_token.decimals())
        collateral = data.draw(
            token_amounts(decimals, min_value=1, max_value=1_000_000),
            label="health_preview_add_collateral",
        )

        preview = self.controller.add_collateral_health_preview(
            collateral, borrower, False
        )
        preview_full = self.controller.add_collateral_health_preview(
            collateral, borrower, True
        )

        self.add_collateral(borrower, collateral)
        self.assert_health_matches_preview(borrower, preview, False)
        self.assert_health_matches_preview(borrower, preview_full, True)
        event("stateful:add_collateral")
        event("stateful:health_preview:add_collateral")

    @precondition(lambda self: len(self.borrowers) > 0)
    @rule(data=data())
    def borrow_more_with_health_preview(self, data):
        note("[BORROW MORE HEALTH PREVIEW]")
        borrower = data.draw(
            sampled_from(self.borrowers), label="health_preview_borrow_borrower"
        )
        assume(self.controller.health(borrower, False) > 0)

        _collateral, _x, _debt, N = self.controller.user_state(borrower)
        d_collateral, d_debt = data.draw(
            loan_increments_for_borrow_more(self.controller, borrower, N),
            label="health_preview_borrow_more_increments",
        )

        preview = self.controller.borrow_more_health_preview(
            d_collateral, d_debt, borrower, False
        )
        preview_full = self.controller.borrow_more_health_preview(
            d_collateral, d_debt, borrower, True
        )

        self.borrow_more(borrower, d_collateral, d_debt)
        self.assert_health_matches_preview(borrower, preview, False)
        self.assert_health_matches_preview(borrower, preview_full, True)
        event("stateful:health_preview:borrow_more")


class InterestAndCapsStateful(ControllerStateful):
    rate = integers(min_value=0, max_value=10**18 // (365 * 86400))
    cap_multiplier_bps = integers(min_value=0, max_value=20_000)

    @rule(rate=rate)
    def change_rate_and_time(self, rate):
        note("[CHANGE RATE]")
        before = {
            borrower: int(self.controller.debt(borrower)) for borrower in self.borrowers
        }
        self.set_rate(rate)
        boa.env.time_travel(3600)
        self.controller.save_rate()

        for borrower, debt_before in before.items():
            assert self.controller.debt(borrower) >= debt_before
        event("stateful:rate_change")

    @rule(multiplier_bps=cap_multiplier_bps)
    def change_borrow_cap(self, multiplier_bps):
        note("[CHANGE BORROW CAP]")
        total_debt = int(self.controller.total_debt())
        available = int(self.controller.available_balance())
        cap = (total_debt + available) * multiplier_bps // 10_000
        self.set_borrow_cap(cap)
        assert self.controller.borrow_cap() == cap
        event("stateful:borrow_cap_change")
        if cap < total_debt:
            event("stateful:borrow_cap_change:below_debt")

    @invariant()
    def sum_of_debts(self):
        summed = sum(int(self.controller.debt(borrower)) for borrower in self.borrowers)
        total = int(self.controller.total_debt())
        assert abs(summed - total) <= 100


TestHealthPreview = HealthPreviewStateful.TestCase
TestInterestAndCaps = InterestAndCapsStateful.TestCase
