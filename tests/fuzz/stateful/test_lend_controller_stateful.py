import boa
from hypothesis import assume, event, note
from hypothesis.stateful import precondition, rule
from hypothesis.strategies import data, integers, sampled_from

from tests.fuzz.stateful.test_controller_stateful import ControllerStateful


class LendDepositStateful(ControllerStateful):
    @precondition(lambda self: self.vault.maxSupply() > self.vault.totalAssets())
    @rule(data=data())
    def deposit(self, data):
        note("[DEPOSIT]")
        lender_label, lender = self.new_lender("lender")

        vault = self.vault
        max_deposit = int(vault.maxDeposit(lender))
        assume(max_deposit > 0)

        min_required = self.min_vault_deposit()
        token_decimals = int(self.borrowed_token.decimals())
        upper_bound = min(max_deposit, 10**6 * 10**token_decimals)
        assume(min_required <= upper_bound)

        amount = data.draw(
            integers(min_value=min_required, max_value=upper_bound),
            label=f"deposit_amount({lender_label})",
        )

        note(
            f"depositing: lender={lender_label}, amount={amount}, max_deposit={max_deposit}"
        )

        self.deposit_to_vault(lender, amount)
        event("stateful:deposit")


class LendControllerStateful(LendDepositStateful):
    @precondition(lambda self: self.lenders_allowed_to_withdraw())
    @rule(data=data())
    def withdraw(self, data):
        note("[WITHDRAW]")
        vault = self.vault
        lender = data.draw(
            sampled_from(self.lenders_allowed_to_withdraw()), label="withdraw_lender"
        )

        lender_shares = vault.balanceOf(lender)

        amount = data.draw(
            self.withdraw_amounts(lender),
            label=f"withdraw_amount({lender})",
        )

        note(f"withdrawing: lender={lender}, amount={amount}, shares={lender_shares}")
        self.withdraw_from_vault(lender, amount)
        event("stateful:withdraw")


TestLendDeposit = LendDepositStateful.TestCase
TestLendControllerStateful = LendControllerStateful.TestCase
