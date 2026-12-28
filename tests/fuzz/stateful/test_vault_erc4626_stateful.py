import boa
from hypothesis import assume, event, note
from hypothesis.stateful import precondition, rule
from hypothesis.strategies import data, integers, sampled_from

from tests.fuzz.stateful.stateful_base import LlamalendStatefulBase


class VaultERC4626Stateful(LlamalendStatefulBase):
    """
    Focused ERC4626 coverage for the lending vault.

    This intentionally keeps controller borrowing out of the rules and exercises
    the vault API surface that the controller-level state machine only touches
    through deposit/withdraw.
    """

    def bounded_asset_amount(self, data, lender: str, label: str):
        max_deposit = int(self.vault.maxDeposit(lender))
        assume(max_deposit > 0)

        token_decimals = int(self.borrowed_token.decimals())
        upper_bound = min(max_deposit, 10**6 * 10**token_decimals)
        assume(upper_bound > 0)
        return data.draw(integers(min_value=1, max_value=upper_bound), label=label)

    def bounded_share_amount(self, data, lender: str, label: str):
        token_decimals = int(self.borrowed_token.decimals())
        max_assets = min(int(self.vault.maxDeposit(lender)), 10**6 * 10**token_decimals)
        assume(max_assets > 0)

        max_shares = min(
            int(self.vault.maxMint(lender)), int(self.vault.previewDeposit(max_assets))
        )
        assume(max_shares > 0)
        return data.draw(integers(min_value=1, max_value=max_shares), label=label)

    @rule(data=data())
    def deposit_for(self, data):
        note("[VAULT DEPOSIT FOR]")
        sender = boa.env.generate_address(f"vault_sender_{len(self.lenders)}")
        receiver = boa.env.generate_address(f"vault_receiver_{len(self.lenders)}")
        assets = self.bounded_asset_amount(data, receiver, "vault_deposit_assets")

        expected_shares = self.vault.previewDeposit(assets)
        sender_before = self.borrowed_token.balanceOf(sender)
        receiver_shares_before = self.vault.balanceOf(receiver)
        total_assets_before = self.vault.totalAssets()

        boa.deal(self.borrowed_token, sender, assets)
        with boa.env.prank(sender):
            self.borrowed_token.approve(self.vault.address, 2**256 - 1)
            minted = self.vault.deposit(assets, receiver)

        assert minted == expected_shares
        assert self.vault.balanceOf(receiver) - receiver_shares_before == minted
        assert sender_before + assets - self.borrowed_token.balanceOf(sender) == assets
        assert self.vault.totalAssets() >= total_assets_before + assets
        self.lenders.append(receiver)
        event("stateful:vault:deposit_for")

    @rule(data=data())
    def mint_for(self, data):
        note("[VAULT MINT FOR]")
        sender = boa.env.generate_address(f"vault_minter_{len(self.lenders)}")
        receiver = boa.env.generate_address(f"vault_mint_receiver_{len(self.lenders)}")
        shares = self.bounded_share_amount(data, receiver, "vault_mint_shares")

        expected_assets = self.vault.previewMint(shares)
        receiver_shares_before = self.vault.balanceOf(receiver)
        total_assets_before = self.vault.totalAssets()

        boa.deal(self.borrowed_token, sender, expected_assets)
        with boa.env.prank(sender):
            self.borrowed_token.approve(self.vault.address, 2**256 - 1)
            assets = self.vault.mint(shares, receiver)

        assert assets == expected_assets
        assert self.vault.balanceOf(receiver) - receiver_shares_before == shares
        assert self.vault.totalAssets() >= total_assets_before + assets
        self.lenders.append(receiver)
        event("stateful:vault:mint_for")

    @precondition(lambda self: len(self.lenders) > 0)
    @rule(data=data())
    def withdraw(self, data):
        note("[VAULT WITHDRAW]")
        lender = data.draw(sampled_from(self.lenders), label="vault_withdraw_lender")
        max_withdraw = int(self.vault.maxWithdraw(lender))
        assume(max_withdraw > 0)

        assets = data.draw(
            integers(min_value=1, max_value=max_withdraw),
            label="vault_withdraw_assets",
        )
        expected_shares = self.vault.previewWithdraw(assets)
        shares_before = self.vault.balanceOf(lender)
        assets_before = self.borrowed_token.balanceOf(lender)

        with boa.env.prank(lender):
            burned = self.vault.withdraw(assets, lender)

        assert burned == expected_shares
        assert shares_before - self.vault.balanceOf(lender) == burned
        assert self.borrowed_token.balanceOf(lender) - assets_before == assets
        if self.vault.balanceOf(lender) == 0:
            self.lenders.remove(lender)
        event("stateful:vault:withdraw")

    @precondition(lambda self: len(self.lenders) > 0)
    @rule(data=data())
    def redeem(self, data):
        note("[VAULT REDEEM]")
        lender = data.draw(sampled_from(self.lenders), label="vault_redeem_lender")
        max_redeem = int(self.vault.maxRedeem(lender))
        assume(max_redeem > 0)

        shares = data.draw(
            integers(min_value=1, max_value=max_redeem),
            label="vault_redeem_shares",
        )
        expected_assets = self.vault.previewRedeem(shares)
        shares_before = self.vault.balanceOf(lender)
        assets_before = self.borrowed_token.balanceOf(lender)

        with boa.env.prank(lender):
            assets = self.vault.redeem(shares, lender)

        assert assets == expected_assets
        assert shares_before - self.vault.balanceOf(lender) == shares
        assert self.borrowed_token.balanceOf(lender) - assets_before == assets
        if self.vault.balanceOf(lender) == 0:
            self.lenders.remove(lender)
        event("stateful:vault:redeem")

    @precondition(lambda self: len(self.lenders) > 0)
    @rule(data=data())
    def withdraw_owner_for(self, data):
        note("[VAULT WITHDRAW OWNER FOR]")
        owner = data.draw(sampled_from(self.lenders), label="vault_owner")
        max_withdraw = int(self.vault.maxWithdraw(owner))
        assume(max_withdraw > 0)

        spender = boa.env.generate_address("vault_withdraw_spender")
        receiver = boa.env.generate_address("vault_withdraw_receiver")
        assets = data.draw(
            integers(min_value=1, max_value=max_withdraw),
            label="vault_owner_withdraw_assets",
        )
        expected_shares = self.vault.previewWithdraw(assets)

        with boa.env.prank(owner):
            self.vault.approve(spender, expected_shares)
        with boa.env.prank(spender):
            burned = self.vault.withdraw(assets, receiver, owner)

        assert burned == expected_shares
        if self.vault.balanceOf(owner) == 0:
            self.lenders.remove(owner)
        event("stateful:vault:withdraw_owner_for")

    @precondition(lambda self: len(self.lenders) > 0)
    @rule(data=data())
    def redeem_owner_for(self, data):
        note("[VAULT REDEEM OWNER FOR]")
        owner = data.draw(sampled_from(self.lenders), label="vault_redeem_owner")
        max_redeem = int(self.vault.maxRedeem(owner))
        assume(max_redeem > 0)

        spender = boa.env.generate_address("vault_redeem_spender")
        receiver = boa.env.generate_address("vault_redeem_receiver")
        shares = data.draw(
            integers(min_value=1, max_value=max_redeem),
            label="vault_owner_redeem_shares",
        )
        expected_assets = self.vault.previewRedeem(shares)

        with boa.env.prank(owner):
            self.vault.approve(spender, shares)
        with boa.env.prank(spender):
            assets = self.vault.redeem(shares, receiver, owner)

        assert assets == expected_assets
        if self.vault.balanceOf(owner) == 0:
            self.lenders.remove(owner)
        event("stateful:vault:redeem_owner_for")


TestVaultERC4626 = VaultERC4626Stateful.TestCase
