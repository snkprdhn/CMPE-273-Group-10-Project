"""Transformer insulation aging, IEEE C57.91 steady-state hot-spot model (illustrative, per transformer).

Top-oil rise 55 K and hot-spot gradient 25 K at rated load, loss ratio R = 4.5, exponents n = 0.8 and m = 0.8
(the m = 0.8 exponent is applied as K**1.6 = (K**2)**0.8). The aging acceleration factor is 1.0 at a 110 °C hot spot.
"""
import math

DEFAULT_AMBIENT_C = 13.0      # December climatology for San Jose, used when the planner has no weather
MAX_GAP_SECONDS = 30.0        # a longer gap between two samples is not integrated


def hot_spot_c(utilization_pct, ambient_c=DEFAULT_AMBIENT_C):
    k = max(0.0, utilization_pct) / 100
    top_oil = 55 * ((k * k * 4.5 + 1) / 5.5) ** 0.8
    gradient = 25 * k ** 1.6
    return ambient_c + top_oil + gradient


def aging_factor(utilization_pct, ambient_c=DEFAULT_AMBIENT_C):
    """F_AA: hours of insulation life used per hour of operation at this load."""
    return math.exp(15000 / 383 - 15000 / (hot_spot_c(utilization_pct, ambient_c) + 273))


def aging_hours_saved(samples, ambient_c=DEFAULT_AMBIENT_C, max_gap=MAX_GAP_SECONDS):
    """Life hours saved by throttling over a series of (t_seconds, managed_pct, unmanaged_pct).

    Each interval between consecutive samples counts with the earlier sample's values. Samples with an unknown value
    and gaps longer than `max_gap` are skipped. Never negative per interval: throttling only lowers load.
    """
    rows = sorted((t, m, u) for t, m, u in samples if t is not None and m is not None and u is not None)
    saved = 0.0
    for (t0, managed, unmanaged), (t1, _, _) in zip(rows, rows[1:]):
        dt = t1 - t0
        if 0 < dt <= max_gap:
            saved += max(0.0, aging_factor(unmanaged, ambient_c) - aging_factor(managed, ambient_c)) * dt / 3600
    return saved


class AgingLedger:
    """A running total of aging hours saved (and used) that only grows: each interval is counted once.

    Feed it the rolling (t, managed %, unmanaged %) samples of each managed transformer as often as you like.
    Samples older than `started` (the UI process start) or already counted are skipped, so a window that slides
    forward never makes the total shrink.
    """

    def __init__(self, started, max_gap=MAX_GAP_SECONDS):
        self.started = started
        self.max_gap = max_gap
        self.last = {}                 # transformer -> (t, managed, unmanaged) of the newest counted sample
        self.saved = 0.0
        self.used = 0.0
        self.names = set()

    def add(self, name, samples, ambient_c=DEFAULT_AMBIENT_C):
        rows = sorted((t, m, u) for t, m, u in samples
                      if t is not None and m is not None and u is not None and t >= self.started)
        prev = self.last.get(name)
        for row in rows:
            if prev is not None and row[0] <= prev[0]:
                continue
            if prev is not None:
                dt = row[0] - prev[0]
                if 0 < dt <= self.max_gap:
                    managed = aging_factor(prev[1], ambient_c)
                    self.saved += max(0.0, aging_factor(prev[2], ambient_c) - managed) * dt / 3600
                    self.used += managed * dt / 3600
            prev = row
        if prev is not None:
            self.last[name] = prev
            self.names.add(name)
        return self.saved

    def wear_avoided_pct(self):
        """Share of the insulation wear the unmanaged load would have caused that throttling avoided, or None."""
        total = self.saved + self.used
        return 100 * self.saved / total if total > 0 else None
