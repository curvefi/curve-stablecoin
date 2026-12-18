import boa
import pytest

from tests.utils import filter_logs
from tests.utils.constants import WAD

DEFAULTS = (30 * WAD // 100, 25 * WAD // 100, 90 * WAD // 100)


def test_default(shrink_zap, borrower):
    assert shrink_zap.params(borrower) == (*DEFAULTS, False)


@pytest.mark.parametrize(
    "values", [(0, 0, 0), (WAD, WAD, WAD), (WAD // 2, WAD // 5, WAD // 5)]
)
def test_set(shrink_zap, borrower, keeper, values):
    shrink_zap.set_params(*values, sender=borrower)

    logs = filter_logs(shrink_zap, "SetParams")
    assert len(logs) == 1
    assert (
        logs[0].user,
        logs[0].health_lost,
        logs[0].min_budget_used,
        logs[0].max_budget_used,
    ) == (
        borrower,
        *values,
    )
    assert shrink_zap.params(borrower) == (*values, True)
    assert shrink_zap.params(keeper) == (*DEFAULTS, False)


@pytest.mark.parametrize(
    "values, reason",
    [
        ((WAD + 1, 0, WAD), "health_lost above 1"),
        ((0, WAD // 2 + 1, WAD // 2), "min above max"),
        ((0, 0, WAD + 1), "max_budget_used above 1"),
    ],
)
def test_out_of_range(shrink_zap, borrower, values, reason):
    with boa.reverts(reason):
        shrink_zap.set_params(*values, sender=borrower)
