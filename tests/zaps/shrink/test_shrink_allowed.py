import boa
import pytest

from tests.utils.constants import WAD
from tests.zaps.shrink.conftest import HOUR, Measure


def to_wad(share) -> int:
    return int(share * WAD)


def allowed(m: Measure, health_lost, min_budget_used, max_budget_used) -> bool:
    return m.loss >= min_budget_used * m.budget and (
        m.loss >= health_lost * m.fresh or m.loss >= max_budget_used * m.budget
    )


@pytest.mark.parametrize(
    "params",
    [
        lambda m, nudge: (m.loss / m.fresh * nudge, 0, 1),
        lambda m, nudge: (0, m.loss / m.budget * nudge, 1),
        lambda m, nudge: (1, 0, m.loss / m.budget * nudge),
    ],
    ids=["health_lost", "min_budget_used", "max_budget_used"],
)
def test_each_param_decides(
    shrink_zap, controller, borrower, convert_bands, lose_health, measure, params
):
    """With the other two switched off, a param just under the position's state allows a shrink
    and one just over it does not."""
    convert_bands(3)
    lose_health(0.35)
    m = measure()
    assert 0 < m.loss < m.fresh and m.loss < m.budget

    shrink_zap.set_params(*map(to_wad, params(m, 0.99)), sender=borrower)
    assert shrink_zap.shrink_allowed(controller, borrower)

    shrink_zap.set_params(*map(to_wad, params(m, 1.01)), sender=borrower)
    assert not shrink_zap.shrink_allowed(controller, borrower)


@pytest.mark.parametrize("bands", [0.5, 3, 6])
def test_defaults_follow_the_rule(
    shrink_zap, controller, borrower, convert_bands, measure, bands
):
    """As interest eats health, the zap with default params agrees with the rule at every step."""
    convert_bands(bands)
    seen = set()
    for _ in range(100):
        expected = allowed(measure(), 0.3, 0.25, 0.9)
        assert shrink_zap.shrink_allowed(controller, borrower) == expected
        seen.add(expected)
        boa.env.time_travel(12 * HOUR)
    assert seen == {False, True}


def test_not_converted(shrink_zap, controller, borrower, loan, lose_health):
    lose_health(0.5)
    shrink_zap.set_params(0, 0, 0, sender=borrower)
    assert not shrink_zap.shrink_allowed(controller, borrower)
