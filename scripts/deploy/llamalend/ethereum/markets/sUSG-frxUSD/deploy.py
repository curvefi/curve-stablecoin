#!/usr/bin/env python3
"""
Deploy the sUSG/frxUSD LlamaLend V2 market on Ethereum Mainnet.

Borrowed token: frxUSD. Collateral: sUSG (Tangent's ERC4626 savings vault on USG).

Per market this deploys, in order:
    1. UsgAggregatorAdapter() -> USD per USG: Tangent's aggregator of USG's
       Curve pools (their EMA prices weighted by LP supply), capped at 1.
    2. ERC4626EMAWrapper(adapter, sUSG, 866) -> USD per sUSG.
         Share-price increases are smoothed; falls pass through immediately.
         frxUSD is counted at $1.
    3. DeltaPPSRateCalculator(sUSG) -> growth of sUSG's share price across
       up to 7 daily records.
    4. HyperbolicDynamicMP(controller, rate_calculator, curve params...) -
       borrow rate follows sUSG's realized yield.
    5. factory.create(frxUSD, sUSG, ... oracle, monetary_policy, supply_limit).
    6. GaugeFactory.deploy_gauge(vault) - liquidity gauge over the vault's ERC4626
       shares, i.e. the lender side of CRV emissions.

create() stores the rate calculator's first record, and the borrow cap stays
zero until the activation vote executes about a week later. The first borrow
therefore reads sUSG's yield over that week, not the policy's 1% floor.

The gauge factory is permissionless. With --create-vote, the same deploying
account proposes an Ownership DAO vote to set the borrow cap and admin fee,
and register the vault gauge (type 0, zero weight). Activation requires
governance to pass and execute the vote.

HyperbolicDynamicMP binds its Controller as an immutable set in the constructor, but
the Controller is only created inside factory.create() (which itself needs the
monetary policy address).  To deploy the monetary policy *before* the market -
and avoid a post-create set_monetary_policy swap - the Controller address is
precomputed: factory.create() deploys vault -> amm -> controller as three
consecutive CREATEs, so the controller lands at address(factory, nonce + 2).
The constructor only stores the controller (it does not call it), so a
precomputed address is safe; a wrong prediction makes create() revert (fail
safe) rather than silently misconfigure.

The deployment report is saved before proposing, then updated with the vote ID.
Existing reports are never overwritten by another deployment. Use a separate
--report-path for dry runs. --create-vote requires ETHERSCAN_API_KEY (or ETHERSCAN_KEY)
and, for live proposals, PINATA_TOKEN. Dry runs propose only on the fork.

Run:
    # dry-run against a fork
    MAINNET_RPC_URL=... python scripts/deploy/llamalend/ethereum/markets/\
sUSG-frxUSD/deploy.py --dry-run --account-name <name>

    # broadcast
    MAINNET_RPC_URL=... python scripts/deploy/llamalend/ethereum/markets/\
sUSG-frxUSD/deploy.py --account-name <name>
"""

import argparse
import json
import os
import time
from getpass import getpass
from pathlib import Path

import boa
import curve_dao
from boa.network import NetworkEnv
from boa.rpc import EthereumRPC
from eth_account import account
from eth_utils import to_canonical_address, to_checksum_address
from eth._utils.address import generate_contract_address


CHAIN_ID = 1

# --- Tokens ---
FRXUSD = "0xCAcd6fd266aF91b8AeD52aCCc382b4e165586E29"  # borrowed
SUSG = "0xF17D6f98A5C6EAA99d149079984119e0A4EF6900"  # collateral

# --- Liquidity gauge factory ---
# Deploys the gauge over the vault's ERC4626 shares - CRV for lenders.
GAUGE_FACTORY = "0x64e1a69732fAC63F6790b3d8a34C5D713cC623E6"
# Share-price upside EMA horizon. 866 seconds gives about a 10-minute half-life.
EMA_TIME = 866

# --- Contract sources ---
USG_AGGREGATOR_ADAPTER = (
    "curve_stablecoin/price_oracles/v2/adapters/UsgAggregatorAdapter.vy"
)
ERC4626_EMA_WRAPPER = "curve_stablecoin/price_oracles/v2/ERC4626EMAWrapper.vy"
RATE_CALCULATOR = (
    "curve_stablecoin/mpolicies/v2/rate_calculators/DeltaPPSRateCalculator.vy"
)
HYPERBOLIC_DYNAMIC_MP = "curve_stablecoin/mpolicies/v2/HyperbolicDynamicMP.vy"
LEND_FACTORY = "curve_stablecoin/lending/LendFactory.vy"
CONFIGURATOR = "curve_stablecoin/Configurator.vy"
LEND_CONTROLLER = "curve_stablecoin/lending/LendController.vy"
GAUGE_FACTORY_INTERFACE = "curve_stablecoin/interfaces/IGaugeFactory.vyi"

# --- Hyperbolic dynamic monetary policy curve — subject to governance review ---
TARGET_UTILIZATION = 90 * 10**16  # 90%
LOW_RATIO = 5 * 10**17  # 0.5x sUSG's yield at 0% utilization
HIGH_RATIO = 5 * 10**18  # 5x sUSG's yield at 100% utilization
RATE_SHIFT = 0  # no flat shift

# --- Market risk parameters (stable/stable) — subject to governance review ---
A = 150
FEE = 4 * 10**15  # 0.4%; below the AMM's 4/A cap
LOAN_DISCOUNT = 35 * 10**15  # 3.5%
LIQUIDATION_DISCOUNT = 17 * 10**15  # 1.7%
SUPPLY_LIMIT = 2**256 - 1  # unlimited; borrow cap set separately

# --- Activation proposal (Ownership DAO) ---
BORROW_CAP = 370_000 * 10**18  # frxUSD
ADMIN_FEE = 10**17  # 10%
GAUGE_CONTROLLER = "0x2F50D538606Fa9EDD2B11E2446BEb18C9D5846bB"
# Factory/Configurator admin. The Ownership agent reaches the Configurator through
# EDAO_PROXY.execute(configurator, calldata).
EDAO_PROXY = "0xeDA010c47aeF0574fe98D02B0de3648f81Daf149"
OLD_EDAO_PROXY = "0xeDA020b067872717901916a3B8C724C21f6080d1"
VOTE_DAO = curve_dao.DAO.OWNERSHIP


def _load_account(fname: str) -> account.LocalAccount:
    path = os.path.expanduser(
        os.path.join("~", ".brownie", "accounts", fname + ".json")
    )
    with open(path, "r") as f:
        pkey = account.decode_keyfile_json(json.load(f), getpass())
        return account.Account.from_key(pkey)


def _factory_nonce(factory_addr: str) -> int:
    """Current nonce of the factory account (works on fork and network envs)."""
    getter = getattr(boa.env, "_get_nonce", None)  # NetworkEnv
    if getter is not None:
        return int(getter(factory_addr), 16)
    return boa.env.evm.vm.state.get_nonce(to_canonical_address(factory_addr))  # fork


def _predict_controller(factory_addr: str) -> str:
    """
    Controller address that factory.create() will produce.
    create() deploys vault (nonce), amm (nonce+1), controller (nonce+2).
    """
    nonce = _factory_nonce(factory_addr)
    return to_checksum_address(
        generate_contract_address(to_canonical_address(factory_addr), nonce + 2)
    )


def _create_activation_vote(
    configurator,
    proxy_addr: str,
    controller_addr: str,
    gauge_addr: str,
    dry_run: bool,
    etherscan_api_key: str,
    pinata_token: str | None,
) -> int:
    # The Configurator's admin is the eDAO proxy, not the agent, so its calls
    # go agent -> proxy.execute(configurator, calldata). The calldata is encoded
    # here, before it goes into the vote script.
    def via_proxy(calldata: bytes) -> tuple:
        return (proxy_addr, "execute", configurator.address, calldata)

    # The GaugeController is owned by the agent directly. The vault gauge is
    # added with type 0 and zero initial weight.
    actions = [
        via_proxy(
            configurator.set_borrow_cap.prepare_calldata(controller_addr, BORROW_CAP)
        ),
        via_proxy(
            configurator.set_admin_percentage.prepare_calldata(
                controller_addr, ADMIN_FEE
            )
        ),
        (GAUGE_CONTROLLER, "add_gauge", gauge_addr, 0, 0),
    ]
    description = (
        "Activate sUSG/frxUSD LlamaLend V2 on Ethereum: "
        f"set a {BORROW_CAP // 10**18:,} frxUSD borrow cap and "
        f"{ADMIN_FEE / 10**16:g}% admin fee, and register the vault gauge "
        "with type 0 and zero initial weight."
    )
    return curve_dao.create_vote(
        VOTE_DAO,
        actions,
        description,
        etherscan_api_key=etherscan_api_key,
        pinata_token=pinata_token,
        is_simulation=dry_run,
    )


def _deploy(
    deployer: str,
    dry_run: bool,
    report_path: Path,
    factory_deployment: Path,
    create_vote: bool = False,
    etherscan_api_key: str | None = None,
    pinata_token: str | None = None,
) -> None:
    if report_path.exists():
        raise SystemExit(f"Deployment report already exists: {report_path}")
    chain_id = (
        boa.env.get_chain_id()
        if hasattr(boa.env, "get_chain_id")
        else boa.env.evm.patch.chain_id
    )
    assert chain_id == CHAIN_ID, "Ethereum mainnet required"
    if dry_run:
        boa.env.eoa = deployer
        boa.env.set_balance(deployer, 10**30)
    else:
        boa.env.suppress_debug_tt()

    existing = json.loads(factory_deployment.read_text())
    contracts = existing.get("contracts", existing)
    factory = boa.load_partial(LEND_FACTORY).at(contracts["factory"])
    configurator = boa.load_partial(CONFIGURATOR).at(contracts["configurator"])
    assert not existing.get("dry_run"), "Factory deployment is a dry-run report"
    assert existing["chain_id"] == CHAIN_ID
    assert configurator.default_admin() == factory.admin()
    assert not factory.paused(), "Lending factory is paused"

    if create_vote:
        assert boa.env.eoa == deployer, "Proposer must be the deploying account"
        dao = curve_dao.get_dao_parameters(VOTE_DAO)
        agent = to_checksum_address(dao["agent"])
        # The factory/configurator admin is the eDAO proxy; the vote calls
        # EDAO_PROXY.execute(configurator, calldata) from the Ownership agent.
        proxy_addr = to_checksum_address(EDAO_PROXY)
        handoff_pending = factory.admin() == OLD_EDAO_PROXY
        if dry_run and handoff_pending:
            # Rehearse the DAO handoff on forks taken before the migration vote.
            old_proxy = boa.from_etherscan(OLD_EDAO_PROXY, api_key=etherscan_api_key)
            with boa.env.prank(agent):
                old_proxy.execute(
                    factory.address,
                    factory.transfer_ownership.prepare_calldata(proxy_addr),
                )
                old_proxy.execute(
                    configurator.address,
                    configurator.set_owner.prepare_calldata(proxy_addr),
                )
        elif handoff_pending:
            # A live vote proposed before the handoff can execute only after it.
            print(
                "  NOTE: the old eDAO proxy still owns the factory and Configurator; "
                "the activation vote can execute only after the handoff vote"
            )
        assert (handoff_pending and not dry_run) or (
            configurator.default_admin() == factory.admin() == proxy_addr
        ), f"The unified eDAO proxy {proxy_addr} must own the Configurator and factory"
        proxy = boa.from_etherscan(
            proxy_addr, name="eDAOProxy", api_key=etherscan_api_key
        )
        assert hasattr(proxy, "execute"), "eDAO proxy has no execute() method"
        assert proxy.dao() == agent, "eDAO proxy DAO must be the Ownership agent"
        voting = boa.from_etherscan(dao["voting"], api_key=etherscan_api_key)
        assert voting.canCreateNewVote(deployer), "Deployer is not eligible to propose"

    # 1. USG price: Tangent's pool aggregator, capped at 1.
    usg_adapter = boa.load_partial(USG_AGGREGATOR_ADAPTER).deploy()
    # 2. Oracle: the USG price times sUSG's share price.
    oracle = boa.load_partial(ERC4626_EMA_WRAPPER).deploy(
        usg_adapter.address, SUSG, EMA_TIME
    )
    usg_price = usg_adapter.price()
    price = oracle.price()
    print(f"  USG/USD: {usg_price / 10**18:.6f}")
    print(f"  sUSG/USD: {price / 10**18:.6f}")
    # The oracle does not revert on a vault whose decimals differ from its asset's,
    # or that has a decimals offset: it reports a price off by a power of ten.
    # USG below $1 can take a correctly scaled price under 1, so the floor is 0.5.
    assert 5 * 10**17 <= price < 10**19, "oracle price is not 1e18-scaled"
    assert oracle.ORACLE() == usg_adapter.address
    assert oracle.VAULT() == SUSG

    # 3. Rate calculator reading the same vault.
    rate_calculator = boa.load_partial(RATE_CALCULATOR).deploy(SUSG)

    # 4. Monetary policy, bound to the (precomputed) controller create() will deploy.
    predicted_controller = _predict_controller(factory.address)
    monetary_policy = boa.load_partial(HYPERBOLIC_DYNAMIC_MP).deploy(
        predicted_controller,
        rate_calculator.address,
        TARGET_UTILIZATION,
        LOW_RATIO,
        HIGH_RATIO,
        RATE_SHIFT,
    )

    # 5. Create the market (deploys vault, controller, amm and wires everything).
    assert _predict_controller(factory.address) == predicted_controller, (
        "Factory nonce changed; deploy a new monetary policy before creating the market"
    )
    deployed = factory.create(
        FRXUSD,
        SUSG,
        A,
        FEE,
        LOAN_DISCOUNT,
        LIQUIDATION_DISCOUNT,
        oracle.address,
        monetary_policy.address,
        SUPPLY_LIMIT,
        sender=deployer,
    )
    vault_addr, controller_addr, amm_addr = deployed
    assert to_checksum_address(controller_addr) == predicted_controller, (
        f"controller address mismatch: predicted {predicted_controller}, "
        f"got {to_checksum_address(controller_addr)}"
    )
    # create() saved the rate through the policy, which stored the first record.
    assert rate_calculator.pps_records(0)[1] > 0, "first rate record not stored"

    # 6. Deploy the vault liquidity gauge permissionlessly.
    gauge_factory = boa.load_vyi(GAUGE_FACTORY_INTERFACE).at(GAUGE_FACTORY)
    gauge_addr = to_checksum_address(
        str(gauge_factory.deploy_gauge(vault_addr, sender=deployer))
    )
    # One gauge per LP token: a second deploy_gauge for this vault would revert.
    assert (
        to_checksum_address(str(gauge_factory.get_gauge_from_lp_token(vault_addr)))
        == gauge_addr
    ), "gauge not registered for the vault"

    controller = boa.load_partial(LEND_CONTROLLER).at(controller_addr)
    # Read the initial settings for the deployment report.
    borrow_cap = controller.borrow_cap()
    admin_fee = controller.admin_percentage()
    report = {
        "chain_id": chain_id,
        "deployer": deployer,
        "dry_run": dry_run,
        "timestamp": int(time.time()),
        "market": "sUSG/frxUSD",
        "factory": factory.address,
        "configurator": configurator.address,
        "usg_adapter": usg_adapter.address,
        "price_oracle": oracle.address,
        "rate_calculator": rate_calculator.address,
        "monetary_policy": monetary_policy.address,
        "vault": vault_addr,
        "controller": controller_addr,
        "amm": amm_addr,
        "gauge": gauge_addr,
        "params": {
            "borrowed_token": FRXUSD,
            "collateral_token": SUSG,
            "ema_time": EMA_TIME,
            "A": A,
            "fee": FEE,
            "loan_discount": LOAN_DISCOUNT,
            "liquidation_discount": LIQUIDATION_DISCOUNT,
            "supply_limit": SUPPLY_LIMIT,
            "target_utilization": TARGET_UTILIZATION,
            "low_ratio": LOW_RATIO,
            "high_ratio": HIGH_RATIO,
            "rate_shift": RATE_SHIFT,
            "borrow_cap": borrow_cap,
            "admin_fee": admin_fee,
            "gauge_factory": GAUGE_FACTORY,
            "initial_usg_price": usg_price,
            "initial_price": price,
        },
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("x") as f:
        f.write(json.dumps(report, indent=2) + "\n")

    if create_vote:
        vote_id = _create_activation_vote(
            configurator,
            proxy_addr,
            controller_addr,
            gauge_addr,
            dry_run,
            etherscan_api_key,
            pinata_token,
        )
        report["activation_vote_id"] = vote_id
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        print("Activation vote:", vote_id)

        if dry_run:
            # Pass and execute the vote on the fork to prove the proxy routing works.
            curve_dao.simulate(vote_id, VOTE_DAO, etherscan_api_key)
            assert controller.borrow_cap() == BORROW_CAP, "borrow cap not set"
            assert controller.admin_percentage() == ADMIN_FEE, "admin fee not set"
            print("Vote simulation: executed OK, controller settings applied")
            borrow_cap = controller.borrow_cap()
            admin_fee = controller.admin_percentage()

    print(f"Controller borrow cap    : {borrow_cap / 10**18:,.0f} frxUSD")
    print(f"Controller admin fee     : {admin_fee / 10**16:g}%")
    print("Market:", report["market"])
    print("USG Adapter:", usg_adapter.address)
    print("Price Oracle:", oracle.address, f"(price={price / 10**18:.6f})")
    print("Rate Calculator:", rate_calculator.address)
    print("Monetary Policy:", monetary_policy.address)
    print("Vault:", vault_addr)
    print("Controller:", controller_addr)
    print("AMM:", amm_addr)
    print("Gauge (vault):", gauge_addr)
    print("Report:", report_path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deploy LlamaLend V2 sUSG/frxUSD on Mainnet"
    )
    parser.add_argument("--rpc-url", default=os.environ.get("MAINNET_RPC_URL"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--create-vote",
        action="store_true",
        help="Propose market activation from the deploying account after deployment",
    )
    parser.add_argument(
        "--etherscan-api-key",
        default=os.environ.get("ETHERSCAN_API_KEY") or os.environ.get("ETHERSCAN_KEY"),
    )
    parser.add_argument("--pinata-token", default=os.environ.get("PINATA_TOKEN"))
    parser.add_argument(
        "--account-name",
        default=os.environ.get("ACCOUNT_NAME"),
        help="Brownie account name",
    )
    parser.add_argument(
        "--factory-deployment",
        default="deployments/llamalend/ethereum/factory.jsonc",
        help="Path to the factory deployment JSON to read factory/configurator from",
    )
    parser.add_argument(
        "--report-path",
        default="deployments/llamalend/ethereum/markets/sUSG-frxUSD.jsonc",
        help="Where to write the deployment report",
    )
    args = parser.parse_args()

    if not args.rpc_url:
        raise SystemExit("Missing --rpc-url or MAINNET_RPC_URL")

    report_path = Path(args.report_path)
    factory_deployment = Path(args.factory_deployment)
    if not factory_deployment.exists():
        raise SystemExit(f"Factory deployment not found: {factory_deployment}")

    if not args.account_name:
        raise SystemExit("Missing --account-name or ACCOUNT_NAME")

    if args.create_vote:
        if not args.etherscan_api_key:
            raise SystemExit(
                "--create-vote needs --etherscan-api-key or ETHERSCAN_API_KEY"
            )
        if not args.dry_run and not args.pinata_token:
            raise SystemExit("--create-vote needs --pinata-token or PINATA_TOKEN")

    if args.dry_run:
        deployer = _load_account(args.account_name).address
        with boa.fork(args.rpc_url):
            _deploy(
                deployer,
                dry_run=True,
                report_path=report_path,
                factory_deployment=factory_deployment,
                create_vote=args.create_vote,
                etherscan_api_key=args.etherscan_api_key,
                pinata_token=args.pinata_token,
            )
    else:
        acct = _load_account(args.account_name)
        with boa.set_env(NetworkEnv(EthereumRPC(args.rpc_url))):
            boa.env.add_account(acct, force_eoa=True)
            _deploy(
                acct.address,
                dry_run=False,
                report_path=report_path,
                factory_deployment=factory_deployment,
                create_vote=args.create_vote,
                etherscan_api_key=args.etherscan_api_key,
                pinata_token=args.pinata_token,
            )


if __name__ == "__main__":
    main()
