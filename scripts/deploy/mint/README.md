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
The borrower needs a V1 loan with no crvUSD in its bands and no loan on the
destination. Both markets must use the same collateral. V2 must have enough
liquidity and accept the full debt at the requested band count.

1. Approve the zap on the collateral ERC20 for more than the expected returned amount:
   anyone can add collateral to a V1 loan, and the zap pulls all that V1 returns.
2. Call `V2.approve(zap, true)` from the borrower. This grants broad controller permissions.
3. Call `zap.migrate(v1Id, v2Id, bands, maxDebt, minHealth)` from that borrower.
   Use global factory indices, a debt cap in wei including accrued interest, and
   the minimum acceptable V2 health with full=true scaled by 1e18.
4. Revoke the controller approval and any unspent ERC20 allowance, including after a failed migration.

V2 sends the principal to the zap. The callback repays V1, measures the collateral
returned to the borrower and supplies exactly that increase to V2. WETH stays
wrapped. A failed callback or health check reverts the whole migration. Earlier
approval transactions remain in effect.

## Tests

```sh
uv run python -m pytest tests/integration/migration_zap_mint
WEB3_PROVIDER_URL="$MAINNET_RPC_URL" uv run python -m pytest tests/forked/migration_zap_mint tests/forked/mint_factory_new_implementations
```

The historical migration test needs Ethereum archive access at block 26699536.
