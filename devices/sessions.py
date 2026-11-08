"""Simulated charging sessions on the hero chargers: home drivers and the SJ Logistics depot.

Pure model with an injectable clock; the fleet runner feeds it one update per charger reading.
Charge level integrates delivered power with a demo acceleration (FLEET_SOC_ACCEL, default 20).
A session ends when the car reaches its target or departs; a new car then arrives at 20 to 50%.
Protected sessions (Boost, or a van that would miss its departure) report telemetry priority 100.

On time: throttles are short and protected sessions are never newly throttled, so a throttled or protected session
is projected at the maximum rate and any other at its current rate. `eta_ready` is that projection and
`on_time = eta_ready <= departure_time`. `at_risk` means the target cannot be reached by departure even at the
maximum rate from now.
"""
from datetime import timedelta, timezone
import math
import os
import threading

from devices.common import bounded_float, instant, utc

DEPOT = 'tx-004'
DEPOT_NAME = 'SJ Logistics Depot'
DRIVER, VAN = 'DRIVER', 'DEPOT_VAN'
MAX_RATE_KW, MIN_RATE_KW = 7.2, 1.0
VAN_KWH, VAN_MODEL, VAN_TARGET = 80.0, 'Ford E-Transit', 90.0
BOOST_MINUTES = (15, 30, 60)
BOOST_SLOTS, PROTECTED_VANS = 2, 3
RISK_MARGIN = 1.2
PROTECTED_PRIORITY = 100
THROTTLE_TOLERANCE_KW = .05
NAMES = ('Alex', 'Maya', 'Jordan', 'Priya', 'Sam', 'Diego', 'Lena', 'Omar',
         'Grace', 'Kenji', 'Sofia', 'Ravi', 'Nora', 'Leo', 'Ava', 'Mateo')
MODELS = ('Tesla Model 3', 'Chevrolet Bolt EV', 'Hyundai Ioniq 5', 'Kia EV6',
          'Ford Mustang Mach-E', 'Nissan Leaf', 'Volkswagen ID.4', 'Polestar 2')


def _frac(*parts):
    from devices.fleet import frac   # deferred: fleet imports this module
    return frac(*parts)


def ts(value):
    """UTC ISO timestamp with 'Z', whole seconds."""
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def base_priority(device):
    return 1 + int(_frac(device) * 3)


def accel_from_env():
    return bounded_float(os.environ.get('FLEET_SOC_ACCEL'), 20)


class BoostFull(Exception):
    def __init__(self, retry_after):
        super().__init__('boost slots full')
        self.retry_after = retry_after


class Session:
    __slots__ = ('device', 'transformer', 'role', 'number', 'name', 'vehicle', 'battery', 'soc', 'target',
                 'departure', 'boost_until', 'throttled_seconds', 'rate', 'offered', 'commanded',
                 'protected', 'reason', 'updated_at')

    @property
    def session_id(self):
        return f'{self.device}-s{self.number}'


class Sessions:
    """Thread-safe session state for every hero charger."""

    def __init__(self, chargers, clock=utc, accel=None):
        """chargers: iterable of (device_id, transformer_id) for the controllable hero chargers."""
        self.clock = clock
        self.accel = accel_from_env() if accel is None else bounded_float(accel, 20)
        self.lock = threading.RLock()
        self.sessions, self.by_tx = {}, {}
        now = clock()
        for device, tx in sorted(chargers):
            self.by_tx.setdefault(tx, []).append(device)
        for tx, devices in self.by_tx.items():
            # Vans depart on a rolling schedule: the first ones 10 to 100 minutes out, evenly staggered.
            order = sorted(devices, key=lambda d: (_frac(d, 'stagger'), d))
            for device in devices:
                first = None
                if tx == DEPOT:
                    rank = order.index(device)
                    first = now + timedelta(minutes=10 + 90 * rank / max(1, len(devices) - 1))
                self.sessions[device] = self._arrive(device, tx, 1, now, first)
            self._protect(tx, now)

    # -- model -------------------------------------------------------------------------------
    def _arrive(self, device, tx, number, now, departure=None):
        s = Session()
        s.device, s.transformer, s.number = device, tx, number
        s.role = VAN if tx == DEPOT else DRIVER
        pick = lambda tag: _frac(device, number, tag)
        if s.role == VAN:
            s.name, s.vehicle, s.battery, s.target = f'Van {device[-2:]}', VAN_MODEL, VAN_KWH, VAN_TARGET
            minutes = 60 + 60 * pick('departure')
        else:
            s.name = NAMES[int(pick('name') * len(NAMES))]
            s.vehicle = MODELS[int(pick('model') * len(MODELS))]
            s.battery = float(60 + int(pick('battery') * 23))
            s.target = float(80 + 5 * int(pick('target') * 3))
            minutes = 30 + 60 * pick('departure')
        s.soc = 20 + 30 * pick('soc')
        s.departure = departure or now + timedelta(minutes=minutes)
        s.boost_until, s.throttled_seconds = None, 0.0
        s.rate = s.offered = 0.0
        s.commanded, s.protected, s.reason, s.updated_at = None, False, None, now
        return s

    def _hours_to_target(self, s, rate):
        need = max(0.0, s.target - s.soc) / 100 * s.battery
        return need / (rate * self.accel) if rate > 0 else math.inf

    def _protect(self, tx, now):
        urgent = []
        for device in self.by_tx[tx]:
            s = self.sessions[device]
            if s.boost_until is not None and s.boost_until <= now:
                s.boost_until = None
            s.protected, s.reason = s.boost_until is not None, 'BOOST' if s.boost_until else None
            if s.role == VAN and not s.protected:
                left = (s.departure - now).total_seconds() / 3600
                slack = left - self._hours_to_target(s, MAX_RATE_KW) * RISK_MARGIN
                if slack <= 0 < s.target - s.soc:
                    urgent.append((slack, device))
        # Boosted vans count toward the depot's protected-van cap so Action keeps flexible capacity.
        slots = PROTECTED_VANS - sum(1 for d in self.by_tx[tx] if self.sessions[d].role == VAN and self.sessions[d].protected)
        for _, device in sorted(urgent)[:max(0, slots)]:
            self.sessions[device].protected, self.sessions[device].reason = True, 'DEPARTURE'

    def priority(self, device):
        with self.lock:
            return PROTECTED_PRIORITY if self.sessions[device].protected else base_priority(device)

    def update(self, device, delivered_kw, offered_kw, dt=5.0, commanded_kw=None):
        """Integrate one reading. Returns the telemetry fields for the (possibly new) session."""
        with self.lock:
            s, now = self.sessions[device], self.clock()
            delivered = max(0.0, float(delivered_kw))
            s.soc = min(100.0, s.soc + delivered * dt / 3600 * self.accel / s.battery * 100)
            if delivered < offered_kw - THROTTLE_TOLERANCE_KW:
                s.throttled_seconds += dt
            s.rate, s.offered, s.commanded, s.updated_at = delivered, float(offered_kw), commanded_kw, now
            if s.soc >= s.target or now >= s.departure:
                s = self.sessions[device] = self._arrive(device, s.transformer, s.number + 1, now)
                s.updated_at = now
            self._protect(s.transformer, now)
            return dict(session_id=s.session_id, departure_time=ts(s.departure),
                        priority=PROTECTED_PRIORITY if s.protected else base_priority(device))

    # -- operations -------------------------------------------------------------------------
    def boost(self, device, minutes):
        if isinstance(minutes, bool) or minutes not in BOOST_MINUTES:
            raise ValueError('minutes must be 15, 30 or 60')
        with self.lock:
            s, now = self.sessions[device], self.clock()
            self._protect(s.transformer, now)    # expire old boosts first
            others = [self.sessions[d].boost_until for d in self.by_tx[s.transformer]
                      if d != device and self.sessions[d].boost_until is not None]
            if len(others) >= BOOST_SLOTS:
                raise BoostFull(max(1, math.ceil((min(others) - now).total_seconds())))
            s.boost_until = now + timedelta(minutes=minutes)
            self._protect(s.transformer, now)
            return self._view(s, now)

    def ready_by(self, device, ready_by, target_soc_pct):
        if not isinstance(ready_by, str) or not ready_by.endswith('Z') or 'T' not in ready_by:
            raise ValueError('ready_by must be a UTC timestamp ending in Z')
        try:
            when = instant(ready_by)
        except ValueError:
            raise ValueError('ready_by must be a UTC timestamp ending in Z') from None
        if when.tzinfo is None or when.utcoffset() != timedelta(0):
            raise ValueError('ready_by must be a UTC timestamp ending in Z')
        if (isinstance(target_soc_pct, bool) or not isinstance(target_soc_pct, (int, float))
                or not math.isfinite(target_soc_pct) or not 50 <= target_soc_pct <= 100):
            raise ValueError('target_soc_pct must be a number in 50..100')
        with self.lock:
            s, now = self.sessions[device], self.clock()
            if not now + timedelta(minutes=5) <= when <= now + timedelta(hours=12):
                raise ValueError('ready_by must be between 5 minutes and 12 hours from now')
            s.departure, s.target = when, float(target_soc_pct)
            self._protect(s.transformer, now)
            return self._view(s, now)

    # -- views ------------------------------------------------------------------------------
    def _view(self, s, now):
        commanded = s.commanded if s.commanded is not None and s.commanded < MAX_RATE_KW - 1e-9 else None
        throttled = commanded is not None or s.rate < s.offered - THROTTLE_TOLERANCE_KW
        ready = s.soc >= s.target
        hours = self._hours_to_target(s, MAX_RATE_KW if throttled or s.protected else s.rate)
        eta = now if ready else (now + timedelta(hours=hours) if math.isfinite(hours) else None)
        at_risk = not ready and now + timedelta(hours=self._hours_to_target(s, MAX_RATE_KW)) > s.departure
        status = ('THROTTLED' if throttled else 'PROTECTED' if s.protected
                  else 'READY' if s.soc >= s.target else 'CHARGING')
        return dict(device_id=s.device, transformer_id=s.transformer, role=s.role, name=s.name,
                    vehicle=s.vehicle, battery_kwh=round(s.battery, 1), soc_pct=round(s.soc, 1),
                    target_soc_pct=round(s.target, 1), departure_time=ts(s.departure), rate_kw=round(s.rate, 1),
                    max_rate_kw=MAX_RATE_KW, commanded_rate_kw=None if commanded is None else round(commanded, 1),
                    throttled=throttled, protected=s.protected, protected_reason=s.reason,
                    boost_until=ts(s.boost_until) if s.boost_until else None, status=status,
                    eta_ready=ts(eta) if eta else None, on_time=eta is not None and eta <= s.departure,
                    at_risk=at_risk,
                    throttled_seconds=round(s.throttled_seconds, 1), updated_at=ts(s.updated_at))

    def get(self, device):
        with self.lock:
            s, now = self.sessions[device], self.clock()
            self._protect(s.transformer, now)
            return self._view(s, now)

    def list(self, transformer=None, role=None):
        with self.lock:
            now = self.clock()
            for tx in self.by_tx:
                self._protect(tx, now)
            return [self._view(s, now) for d, s in sorted(self.sessions.items())
                    if (transformer is None or s.transformer == transformer) and (role is None or s.role == role)]

    def __contains__(self, device):
        return device in self.sessions
