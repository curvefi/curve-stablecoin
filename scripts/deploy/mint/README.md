# Ethereum crvUSD mint V2

Run from the repository root with the pinned project environment. Set
`MAINNET_RPC_URL` through your RPC manager. Each run needs a new output directory.

## Rehearsal

```sh
uv run python -m scripts.deploy.mint.deploy --out out/mint-infra
uv run python -m scripts.deploy.mint.deploy --markets markets.json --out out/mint-demo
```

Both commands run on a fork without a signing key. The first deploys a Configurator
owned by the unified proxy, the view, mint controller and AMM blueprints, and the
migration zap. The second also rehearses the Ownership Agent calls. Fork addresses
are temporary. Never submit calls that target simulated deployments.

Supply a JSON array with one object per market. Use the following fields.

| Field | Unit |
| --- | --- |
| collateral | ERC20 address |
| A | integer amplification |
| fee | AMM fee scaled by 1e18 |
| oracle | price oracle address |
| policy | monetary policy address |
| loan_discount | discount scaled by 1e18 |
| liquidation_discount | discount scaled by 1e18 |
| debt_ceiling | crvUSD wei |

Use integer JSON numbers. The deprecated AMM admin fee is fixed at zero.
The factory permits repeated collateral. Review the full list and its order.

## Infrastructure and governance

Only `--broadcast BROWNIE_ACCOUNT` sends transactions. This mode deploys
infrastructure only. Use it once after review and approval, before any V2
registrations. Keep the generated MintController source and report for verification.
The five deployments are separate transactions. If one fails, check the sender's
confirmed transactions before retrying.

To rehearse with actual deployments, supply the original broadcast report.

```sh
uv run python -m scripts.deploy.mint.deploy --deployment out/mint-live/report.json \
  --markets markets.json --out out/mint-vote
```

Review `report.json` against the approved parameters and verified contracts.
The rehearsal checks all three blueprint bytecodes and the configurator and zap
getters. Each item in `calls` is a zero-value Ownership Agent call to
`UnifiedOwnerProxy.execute`. Keep the implementation switch and market creation
together in order. The script does not submit a vote or change V1 limits.
Check the controller IDs from AddMarket after execution.

## Migration

The zap snapshots the next global controller index at deployment. Keep the factory
registry unchanged until activation. Older IDs must be V1 and subsequent IDs must
use the V2 callback ABI. Only use standard, non-rebasing, exact-transfer collateral.
The borrower needs a V1 loan and no loan on the destination. Both markets must use
the same collateral. V2 must have enough liquidity and accept the debt at the
requested band count.

The zap is the deposit callback of the V2 loan. The borrower approves nothing to it.

1. Read `V1.user_state(borrower)`: the collateral and the debt.
2. Let V2 take the collateral. Sign an EIP-2612 permit of the collateral token for the
   V2 controller (wstETH, sfrxETH, tBTC, weETH, cbBTC, LBTC), or call
   `collateral.approve(V2, collateral)` (WBTC and WETH have no permit).
3. Call `V2.create_loan(collateral, debt, bands, borrower, zap, data)` from the borrower.
   `debt` is the V1 debt plus a small margin for the interest that accrues until
   execution. `data` is `abi.encode(v1Id, v2Id, minPrice, (deadline, v, r, s))` with
   global factory indices, the minimum acceptable `price_oracle()` of the V2 AMM and the
   permit, or a zero deadline without one.

V2 sends `debt` to the zap. The callback submits the permit, repays the whole V1 debt
and sends the unused margin to the borrower. V1 returns the collateral to the borrower
and V2 then takes `collateral` from the wallet of its caller, so collateral that someone
else added to the V1 loan stays in the wallet. WETH stays wrapped. A failed callback
reverts the whole migration.

V1 repays a loan that holds crvUSD in its bands only for its owner. V1 markets 6 to 8
have approvals: there `V1.approve(zap, true)` lets the zap repay such a loan, and the
crvUSD from the bands goes to the borrower. In markets 0 to 5 the owner repays V1 directly.

## Tests

```sh
uv run python -m pytest tests/integration/migration_zap_mint
WEB3_PROVIDER_URL="$MAINNET_RPC_URL" uv run python -m pytest tests/forked/migration_zap_mint tests/forked/mint_factory_new_implementations
```

The historical migration test needs Ethereum archive access at block 26699536.
