"""Deploy crvUSD V2 infrastructure or rehearse its DAO activation on Ethereum."""

import argparse
import json
import os
from pathlib import Path
from typing import NamedTuple

import boa
from boa.network import NetworkEnv
from boa.util.eip5202 import DEFAULT_BLUEPRINT_PREAMBLE
from eth_utils import to_checksum_address
from vyper.compiler.settings import OptimizationLevel

from scripts.deploy.llamalend.ethereum.factory.deploy import _load_account
from scripts.deploy.mint.blueprints import ROOT, mint_deployer, mint_source

FACTORY = "0xC9332fdCB1C491Dcc683bAe86Fe3cb70360738BC"
PROXY = "0xeDA010c47aeF0574fe98D02B0de3648f81Daf149"
DAO = "0x40907540d8a6C65c637785e8f8B742ae6b0b9968"
PROXY_ABI = """
@external
@view
def dao() -> address: ...
@external
@payable
def execute(target: address, data: Bytes[4096]) -> Bytes[4096]: ...
"""


class Market(NamedTuple):
    collateral: str
    A: int
    fee: int
    oracle: str
    policy: str
    loan_discount: int
    liquidation_discount: int
    debt_ceiling: int

    def calldata(self, factory) -> bytes:
        for value in (
            self.A,
            self.fee,
            self.loan_discount,
            self.liquidation_discount,
            self.debt_ceiling,
        ):
            if type(value) is not int or value < 0:
                raise ValueError("Use unsigned integers in contract units")
        return factory.add_market.prepare_calldata(
            to_checksum_address(self.collateral),
            self.A,
            self.fee,
            0,
            to_checksum_address(self.oracle),
            to_checksum_address(self.policy),
            self.loan_discount,
            self.liquidation_discount,
            self.debt_ceiling,
        )


def blueprint_deployer(name: str):
    return boa.load_partial(
        ROOT / name, compiler_args={"optimize": OptimizationLevel.CODESIZE}
    )


def deploy() -> dict:
    configurator = boa.load(ROOT / "Configurator.vy", PROXY)
    view = blueprint_deployer("ControllerView.vy").deploy_as_blueprint()
    controller = mint_deployer(view.address, configurator.address).deploy_as_blueprint()
    amm = blueprint_deployer("AMM.vy").deploy_as_blueprint()
    zap = boa.load(ROOT / "zaps/MigrationZapMint.vy", FACTORY)
    return dict(
        configurator=configurator.address,
        view=view.address,
        controller=controller.address,
        amm=amm.address,
        zap=zap.address,
        first_v2=zap.FIRST_V2(),
    )


def rehearse(factory, proxy, contracts: dict, markets: list[Market]) -> list[dict]:
    """Execute each Ownership Agent call on the fork, returning proxy calldata."""
    if isinstance(boa.env, NetworkEnv):
        raise RuntimeError("Rehearsal requires a fork")
    for key, deployer in {
        "controller": mint_deployer(contracts["view"], contracts["configurator"]),
        "view": blueprint_deployer("ControllerView.vy"),
        "amm": blueprint_deployer("AMM.vy"),
    }.items():
        if (
            boa.env.get_code(contracts[key])
            != DEFAULT_BLUEPRINT_PREAMBLE + deployer.compiler_data.bytecode
        ):
            raise ValueError(f"Unexpected {key} blueprint")
    configurator = boa.load_partial(ROOT / "Configurator.vy").at(
        contracts["configurator"]
    )
    zap = boa.load_partial(ROOT / "zaps/MigrationZapMint.vy").at(contracts["zap"])
    if (
        configurator.default_admin() != PROXY
        or zap.FACTORY() != FACTORY
        or zap.FIRST_V2() != contracts["first_v2"]
    ):
        raise ValueError("Unexpected configurator or zap")
    if factory.n_collaterals() != contracts["first_v2"]:
        raise ValueError("Market registry changed since zap deployment")
    calls = []

    def execute(data: bytes):
        proxy.execute(FACTORY, data, sender=DAO)
        calls.append(
            {
                "target": PROXY,
                "data": "0x" + proxy.execute.prepare_calldata(FACTORY, data).hex(),
            }
        )

    execute(
        factory.set_implementations.prepare_calldata(
            contracts["controller"], contracts["amm"]
        )
    )
    for market in markets:
        index = factory.n_collaterals()
        execute(market.calldata(factory))
        controller = boa.load_vyi(ROOT / "interfaces/IController.vyi").at(
            factory.controllers(index)
        )
        if (
            controller.configurator() != contracts["configurator"]
            or controller.available_balance() != market.debt_ceiling
            or controller.collateral_token() != to_checksum_address(market.collateral)
            or factory.debt_ceiling(controller.address) != market.debt_ceiling
        ):
            raise ValueError(f"Unexpected configuration at index {index}")
        # The rate probe is not part of the vote. Discard its effects before the next call.
        with boa.env.anchor():
            controller.save_rate()
        print("Simulated market", index, controller.address, factory.amms(index))
    return calls


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="New output directory")
    parser.add_argument("--markets", type=Path, help="JSON list in raw contract units")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--broadcast", metavar="BROWNIE_ACCOUNT", help="Deploy infrastructure only"
    )
    mode.add_argument(
        "--deployment", type=Path, help="Rehearse from a live deployment report"
    )
    args = parser.parse_args()
    if args.broadcast and args.markets:
        parser.error("Market activation is fork-only")
    if args.deployment and not args.markets:
        parser.error("Provide --markets for activation")
    markets = []
    rows = []
    if args.markets:
        rows = json.loads(args.markets.read_text())
        if not isinstance(rows, list) or not rows:
            parser.error("Expected a non-empty market list")
        markets = [Market(**row) for row in rows]
    url = os.environ["MAINNET_RPC_URL"]
    if args.broadcast:
        boa.set_network_env(url)
        if boa.env.get_chain_id() != 1:
            parser.error("Expected Ethereum mainnet")
    else:
        boa.fork(url)
    factory = boa.load_vyi(ROOT / "interfaces/IControllerFactory.vyi").at(FACTORY)
    proxy = boa.loads_vyi(PROXY_ABI).at(PROXY)
    if factory.admin() != PROXY or proxy.dao() != DAO:
        parser.error("Unexpected factory governance")
    args.out.mkdir(parents=True, exist_ok=False)
    if args.deployment:
        deployment = json.loads(args.deployment.read_text())
        if deployment["fork"] or deployment["factory"] != FACTORY:
            parser.error("Expected a live Ethereum deployment")
        contracts = deployment["contracts"]
    else:
        if args.broadcast:
            boa.env.add_account(_load_account(args.broadcast), force_eoa=True)
        contracts = deploy()
        (args.out / "MintController.vy").write_text(
            mint_source(contracts["view"], contracts["configurator"])
        )
    report = {"factory": FACTORY, "fork": not args.broadcast, "contracts": contracts}
    if markets:
        report["markets"] = rows
        report["calls"] = rehearse(factory, proxy, contracts, markets)
    (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(args.out / "report.json")


if __name__ == "__main__":
    main()
