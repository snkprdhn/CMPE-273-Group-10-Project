"""Synthetic, deterministic map positions for the 25 transformers around SJSU. Not real utility assets."""
import hashlib
import math

SJSU = (37.3352, -121.8811)
RADIUS_KM = 2.5
KM_PER_DEG_LAT = 111.32


def position(transformer_id, center=SJSU, radius_km=RADIUS_KM):
    """(lat, lon) for one transformer: the same ID always lands on the same spot within `radius_km` of `center`."""
    digest = hashlib.sha256(f'gridbalance-geo/{transformer_id}'.encode()).digest()
    u = int.from_bytes(digest[:8], 'big') / 2 ** 64
    v = int.from_bytes(digest[8:16], 'big') / 2 ** 64
    distance = radius_km * (0.15 + 0.85 * math.sqrt(u))     # keep markers off the exact centre and spread by area
    bearing = 2 * math.pi * v
    lat = center[0] + distance * math.cos(bearing) / KM_PER_DEG_LAT
    lon = center[1] + distance * math.sin(bearing) / (KM_PER_DEG_LAT * math.cos(math.radians(center[0])))
    return round(lat, 6), round(lon, 6)


def distance_km(a, b):
    """Haversine distance between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def positions(ids):
    return {name: position(name) for name in ids}


def nearest(point, ids, zoom, max_px=20, where=position):
    """The id positioned (by `where`) closest to `point` (lat, lon), or None when it is more than `max_px` screen pixels away at `zoom`."""
    best = min(ids, key=lambda name: distance_km(point, where(name)), default=None)
    if best is None:
        return None
    metres_per_px = 156543.03 * math.cos(math.radians(point[0])) / 2 ** zoom     # Web Mercator ground resolution
    return best if distance_km(point, where(best)) * 1000 / metres_per_px <= max_px else None


def charger_position(device_id, transformer_id):
    """(lat, lon) for one EV charger: a fixed spot 150 to 400 m from its transformer, so a car always sits next to its feeder."""
    digest = hashlib.sha256(f'gridbalance-geo/{device_id}'.encode()).digest()
    u, v = (int.from_bytes(digest[i:i + 8], 'big') / 2 ** 64 for i in (0, 8))
    lat, lon = position(transformer_id)
    distance, bearing = 0.15 + 0.25 * u, 2 * math.pi * v
    return (round(lat + distance * math.cos(bearing) / KM_PER_DEG_LAT, 6),
            round(lon + distance * math.sin(bearing) / (KM_PER_DEG_LAT * math.cos(math.radians(lat))), 6))
