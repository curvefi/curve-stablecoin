import pytest

from tests.utils import filter_logs
from tests.utils.constants import MAX_UINT256
from tests.zaps.shrink.conftest import DEFAULT_HEALTH_BANDS


def test_default(shrink_zap, borrower):
    assert shrink_zap.params(borrower) == (DEFAULT_HEALTH_BANDS, False)


@pytest.mark.parametrize("health_bands", [0, DEFAULT_HEALTH_BANDS // 2, MAX_UINT256])
def test_set(shrink_zap, borrower, keeper, health_bands):
    shrink_zap.set_params(health_bands, sender=borrower)

    logs = filter_logs(shrink_zap, "SetParams")
    assert len(logs) == 1
    assert (logs[0].user, logs[0].health_bands) == (borrower, health_bands)
    assert shrink_zap.params(borrower) == (health_bands, True)
    assert shrink_zap.params(keeper) == (DEFAULT_HEALTH_BANDS, False)
