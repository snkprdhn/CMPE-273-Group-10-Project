"""Transformer rating and insulation aging (IEEE C57.91 steady-state approximations)."""
import math

DEFAULTS = {'warning_pct': 80.0, 'critical_pct': 95.0, 'recovery_pct': 75.0}
REFERENCE_C = 30.0        # rating loss starts above this ambient
LOSS_PER_C = 0.015        # about 1.5% of rating per degree C above 30 C
MIN_FACTOR, MAX_FACTOR = 0.70, 1.0

# IEEE C57.91 clause 7 constants for a self-cooled (ONAN) transformer.
TOP_OIL_RISE = 55.0       # K at rated load
HOT_SPOT_GRADIENT = 25.0  # K at rated load
LOSS_RATIO = 4.5          # R: load loss / no-load loss
EXPONENT = 0.8            # n = m = 0.8


def rating_factor(temp_c):
    """Fraction of nameplate rating usable at this ambient; never above 1 (never uprated)."""
    factor = 1.0 - LOSS_PER_C * max(0.0, float(temp_c) - REFERENCE_C)
    return round(min(MAX_FACTOR, max(MIN_FACTOR, factor)), 4)


def thresholds(factor):
    """Action thresholds derated by the factor; ordering recovery < warning < critical <= 95 holds for f in (0, 1]."""
    if not 0 < factor <= 1:
        raise ValueError('rating factor must be in (0, 1]')
    return {key: round(value * factor, 2) for key, value in DEFAULTS.items()}


def hot_spot_c(util_pct, ambient_c):
    k = max(0.0, float(util_pct)) / 100
    top_oil = TOP_OIL_RISE * ((k * k * LOSS_RATIO + 1) / (LOSS_RATIO + 1)) ** EXPONENT
    gradient = HOT_SPOT_GRADIENT * k ** (2 * EXPONENT)
    return float(ambient_c) + top_oil + gradient


def aging_factor(util_pct, ambient_c):
    """Aging acceleration F_AA relative to a 110 C hot spot (F_AA = 1 at 110 C)."""
    return math.exp(15000 / 383 - 15000 / (hot_spot_c(util_pct, ambient_c) + 273))


def aging_hours(series_pct, ambient_c, step_s):
    """Equivalent aging hours over a utilization series sampled every step_s seconds."""
    return sum(aging_factor(value, ambient_c) * step_s / 3600 for value in series_pct)
