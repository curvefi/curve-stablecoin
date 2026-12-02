import boa
import pytest

from tests.unitary.price_oracles.usg_aggregator_adapter.conftest import (
    AGGREGATOR_ADDRESS,
    WAD,
)


def test_aggregator_address(adapter):
    assert adapter.USG_AGGREGATOR() == AGGREGATOR_ADDRESS


@pytest.mark.parametrize(
    "aggregator_price, expected",
    [
        (0, 0),
        (WAD // 2, WAD // 2),
        (99 * WAD // 100, 99 * WAD // 100),
        (WAD - 1, WAD - 1),
        (WAD, WAD),
        (WAD + 1, WAD),
        (2**256 - 1, WAD),
    ],
)
def test_cap_and_entrypoints(adapter, aggregator, aggregator_price, expected):
    aggregator.set_value(aggregator_price)
    assert adapter.price() == expected
    assert adapter.price_w() == expected


def test_price_w_writes_to_the_aggregator(adapter, aggregator):
    adapter.price()
    assert aggregator.writes() == 0
    adapter.price_w()
    assert aggregator.writes() == 1


def test_no_adapter_smoothing(adapter, aggregator):
    aggregator.set_value(WAD)
    adapter.price_w()
    aggregator.set_value(99 * WAD // 100)
    assert adapter.price() == 99 * WAD // 100
    assert adapter.price_w() == 99 * WAD // 100
    aggregator.set_value(WAD)
    assert adapter.price() == WAD
    boa.env.time_travel(seconds=866)
    assert adapter.price_w() == WAD


@pytest.mark.parametrize("entrypoint", ["price", "price_w"])
def test_upstream_failure_propagates(adapter, aggregator, entrypoint):
    aggregator.set_fail(True)
    with boa.reverts("aggregator unavailable"):
        getattr(adapter, entrypoint)()
