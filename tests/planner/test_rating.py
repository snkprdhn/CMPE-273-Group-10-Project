import math

import pytest

from planner.rating import aging_factor, aging_hours, hot_spot_c, rating_factor, thresholds


@pytest.mark.parametrize('temp, factor', [(13, 1.0), (30, 1.0), (35, 0.925), (40, 0.85), (50, 0.70), (60, 0.70)])
def test_rating_factor_loses_one_and_a_half_percent_per_degree_above_30(temp, factor):
    assert rating_factor(temp) == pytest.approx(factor)


@pytest.mark.parametrize('factor, expected', [
    (1.0, {'warning_pct': 80.0, 'critical_pct': 95.0, 'recovery_pct': 75.0}),
    (0.85, {'warning_pct': 68.0, 'critical_pct': 80.75, 'recovery_pct': 63.75}),
    (0.925, {'warning_pct': 74.0, 'critical_pct': 87.88, 'recovery_pct': 69.38}),
    (0.70, {'warning_pct': 56.0, 'critical_pct': 66.5, 'recovery_pct': 52.5}),
])
def test_thresholds_scale_defaults_and_stay_ordered(factor, expected):
    t = thresholds(factor)
    assert t == expected
    assert t['recovery_pct'] < t['warning_pct'] < t['critical_pct'] <= 95


@pytest.mark.parametrize('factor', [0, -0.1, 1.01])
def test_thresholds_reject_uprating_or_nonsense(factor):
    with pytest.raises(ValueError):
        thresholds(factor)


def test_rated_load_at_30c_ambient_is_the_110c_reference():
    assert hot_spot_c(100, 30) == pytest.approx(110.0)
    assert aging_factor(100, 30) == pytest.approx(1.0)
    assert aging_hours([100] * 4, 30, 900) == pytest.approx(1.0)


def test_steady_state_hot_spot_terms():
    k = 0.8
    expected = 40 + 55 * ((k * k * 4.5 + 1) / 5.5) ** 0.8 + 25 * k ** 1.6
    assert hot_spot_c(80, 40) == pytest.approx(expected)
    assert aging_factor(80, 40) == pytest.approx(math.exp(15000 / 383 - 15000 / (expected + 273)))


def test_aging_grows_with_load_and_ambient():
    loads = [aging_factor(u, 30) for u in (50, 80, 100, 120)]
    ambients = [aging_factor(90, t) for t in (13, 30, 40)]
    assert loads == sorted(loads) and len(set(loads)) == 4
    assert ambients == sorted(ambients) and len(set(ambients)) == 3
    assert aging_hours([110] * 12, 40, 900) > aging_hours([80.75] * 12, 40, 900) > 0
