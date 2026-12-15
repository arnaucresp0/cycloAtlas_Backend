"""Pure-Python geometry helpers for GPS tracks (no database, no I/O).

Coordinates are always (lon, lat) in EPSG:4326, matching GeoJSON / PostGIS axis order.
The coverage-area pipeline (simplify -> node -> polygonize -> union) will live in this
package too; it is Phase 1 work and runs in the worker, never in the request path.
"""

import math
from collections.abc import Iterable, Sequence

from shapely.geometry import LineString

Coord = tuple[float, float]  # (lon, lat)

EARTH_RADIUS_M = 6_371_008.8
COORD_DECIMALS = 6  # ~0.1 m; finer than any consumer GPS


def haversine_m(a: Coord, b: Coord) -> float:
    lon1, lat1 = map(math.radians, a)
    lon2, lat2 = map(math.radians, b)
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def track_length_m(coords: Sequence[Coord]) -> float:
    return sum(haversine_m(coords[i], coords[i + 1]) for i in range(len(coords) - 1))


def clean_track(points: Iterable[tuple[float | None, float | None]]) -> list[Coord]:
    """Round, drop invalid/null fixes and consecutive duplicates. Input is (lon, lat)."""
    out: list[Coord] = []
    for lon, lat in points:
        if lon is None or lat is None:
            continue
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            continue
        if lon == 0.0 and lat == 0.0:  # "null island": a common bogus first fix
            continue
        c = (round(lon, COORD_DECIMALS), round(lat, COORD_DECIMALS))
        if not out or out[-1] != c:
            out.append(c)
    return out


def to_linestring(coords: Sequence[Coord]) -> LineString:
    return LineString(coords)


def to_ewkt(coords: Sequence[Coord]) -> str:
    return f"SRID=4326;{to_linestring(coords).wkt}"
