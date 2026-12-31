from pathlib import Path

import boa
from boa.contracts.vyper.vyper_contract import VyperDeployer
from eth_utils import to_checksum_address
from vyper.compiler.settings import OptimizationLevel

ROOT = Path(__file__).resolve().parents[3] / "curve_stablecoin"


def mint_source(view: str, configurator: str) -> str:
    """Bind immutable dependencies without changing the legacy factory ABI."""
    source = (ROOT / "MintController.vy").read_text()
    for label, address in (("view blueprint", view), ("configurator", configurator)):
        if not int(address, 16):
            raise ValueError(f"Zero {label}")
        marker = f"# to replace at deployment with {label}"
        lines = source.splitlines(keepends=True)
        (index,) = [i for i, line in enumerate(lines) if marker in line]
        if lines[index].count("empty(address)") != 1:
            raise ValueError(f"Missing placeholder for {label}")
        lines[index] = lines[index].replace(
            "empty(address)", to_checksum_address(address)
        )
        source = "".join(lines)
    return source


def mint_deployer(view: str, configurator: str) -> VyperDeployer:
    return boa.loads_partial(
        mint_source(view, configurator),
        compiler_args={
            "optimize": OptimizationLevel.CODESIZE,
            "experimental_codegen": False,
        },
    )
