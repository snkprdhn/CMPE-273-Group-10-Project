"""Synthetic, deterministic map positions for the 25 transformers around SJSU. Not real utility assets."""
import hashlib
import math

SJSU = (37.3352, -121.8811)
RADIUS_KM = 2.5
KM_PER_DEG_LAT = 111.32


# Fixed spots on residential blocks: OpenStreetMap grid points at least 260 m from motorways, trunk and primary roads,
# 120 m from rail and rivers, and outside parks, water, campus, industrial and commercial land (.tools/qa/geo/pick.py).
# tx-001..tx-005 (the managed ones) are the five closest to SJSU.
POSITIONS = {
    'tx-001': (37.33161, -121.88223),
    'tx-002': (37.33879, -121.87884),
    'tx-003': (37.3352, -121.87093),
    'tx-004': (37.34059, -121.89014),
    'tx-005': (37.34328, -121.8698),
    'tx-006': (37.34688, -121.87545),
    'tx-007': (37.32352, -121.87545),
    'tx-008': (37.34867, -121.88223),
    'tx-009': (37.34688, -121.89014),
    'tx-010': (37.32173, -121.88562),
    'tx-011': (37.337, -121.86302),
    'tx-012': (37.3352, -121.90144),
    'tx-013': (37.32622, -121.86415),
    'tx-014': (37.34867, -121.89692),
    'tx-015': (37.35137, -121.8698),
    'tx-016': (37.34239, -121.85963),
    'tx-017': (37.31454, -121.8811),
    'tx-018': (37.32622, -121.90483),
    'tx-019': (37.31544, -121.8924),
    'tx-020': (37.35676, -121.87771),
    'tx-021': (37.33071, -121.85398),
    'tx-022': (37.35406, -121.89579),
    'tx-023': (37.31813, -121.86302),
    'tx-024': (37.35676, -121.88901),
    'tx-025': (37.3352, -121.90935),
}


def position(transformer_id, center=SJSU, radius_km=RADIUS_KM):
    """(lat, lon) for one transformer: a fixed residential spot, or a stable hashed spot for an unknown ID."""
    if transformer_id in POSITIONS and center == SJSU:
        return POSITIONS[transformer_id]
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
    """(lat, lon) for one EV charger: a fixed spot 60 to 160 m from its transformer, on the same residential blocks."""
    digest = hashlib.sha256(f'gridbalance-geo/{device_id}'.encode()).digest()
    u, v = (int.from_bytes(digest[i:i + 8], 'big') / 2 ** 64 for i in (0, 8))
    lat, lon = position(transformer_id)
    distance, bearing = 0.06 + 0.10 * u, 2 * math.pi * v
    return (round(lat + distance * math.cos(bearing) / KM_PER_DEG_LAT, 6),
            round(lon + distance * math.sin(bearing) / (KM_PER_DEG_LAT * math.cos(math.radians(lat))), 6))
