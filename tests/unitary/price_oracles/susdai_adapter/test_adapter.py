import boa
import pytest

from tests.unitary.price_oracles.susdai_adapter.conftest import (
    FEED_ADDRESS,
    MAX_AGE,
    MAX_ANSWER,
    MIN_ANSWER,
    MISSCALED_ANSWER,
    PINNED_ANSWER,
    WAD,
)
from tests.utils.deployers import SUSDAI_ADAPTER_DEPLOYER


def test_constants(adapter):
    assert adapter.FEED() == FEED_ADDRESS
    assert adapter.MAX_AGE() == MAX_AGE
    assert adapter.MIN_ANSWER() == MIN_ANSWER
    assert adapter.MAX_ANSWER() == MAX_ANSWER


@pytest.mark.parametrize("decimals", [8, 17, 19])
def test_rejects_unexpected_feed_decimals(feed, decimals):
    feed.set_decimals(decimals)
    with boa.reverts(dev="unexpected feed decimals"):
        SUSDAI_ADAPTER_DEPLOYER.deploy()


@pytest.mark.parametrize("shares", [0, 1, 10**6, WAD, 7_000_000 * WAD, 10**30])
def test_scales_shares(adapter, shares):
    assert adapter.convertToAssets(shares) == shares * PINNED_ANSWER // WAD


def test_accepts_answer_at_max_age(adapter, feed):
    feed.set_answer(PINNED_ANSWER, boa.env.evm.patch.timestamp - MAX_AGE)
    assert adapter.convertToAssets(WAD) == PINNED_ANSWER


def test_rejects_stale_answer(adapter, feed):
    feed.set_answer(PINNED_ANSWER, boa.env.evm.patch.timestamp - MAX_AGE - 1)
    with boa.reverts(dev="stale rate"):
        adapter.convertToAssets(WAD)


@pytest.mark.parametrize("answer", [MIN_ANSWER, WAD, PINNED_ANSWER, MAX_ANSWER])
def test_accepts_answers_in_range(adapter, post, answer):
    post(answer)
    assert adapter.convertToAssets(WAD) == answer


@pytest.mark.parametrize(
    "answer",
    [-1, 0, 1, MIN_ANSWER - 1, MAX_ANSWER + 1, MISSCALED_ANSWER, 2**255 - 1, -(2**255)],
)
def test_rejects_answers_out_of_range(adapter, post, answer):
    post(answer)
    with boa.reverts(dev="rate out of range"):
        adapter.convertToAssets(WAD)


def test_upstream_failure_propagates(adapter, feed):
    feed.set_fail(True)
    with boa.reverts("feed unavailable"):
        adapter.convertToAssets(WAD)
