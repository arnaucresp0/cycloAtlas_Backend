"""Test data builders: GPX text and a minimal binary FIT encoder (fitdecode is decode-only)."""

import struct
from datetime import UTC, datetime, timedelta

FIT_EPOCH = datetime(1989, 12, 31, tzinfo=UTC)
_CRC_TABLE = [
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
]  # fmt: skip

START = datetime(2026, 6, 1, 7, 30, 0, tzinfo=UTC)

# A ~5 km loop around Montjuïc, Barcelona: (lon, lat)
LOOP: list[tuple[float, float]] = [
    (2.1500, 41.3640),
    (2.1600, 41.3650),
    (2.1700, 41.3660),
    (2.1720, 41.3600),
    (2.1650, 41.3550),
    (2.1550, 41.3560),
    (2.1480, 41.3600),
    (2.1502, 41.3641),
]


def gpx_text(
    points: list[tuple[float, float]] = LOOP,
    *,
    start: datetime | None = START,
    step_s: int = 60,
    name: str = "Morning Ride",
    segments: int = 1,
    tz_suffix: str = "Z",
) -> str:
    per_seg = max(1, len(points) // segments)
    chunks = [points[i : i + per_seg] for i in range(0, len(points), per_seg)]
    segs = []
    i = 0
    for chunk in chunks:
        pts = []
        for lon, lat in chunk:
            t = ""
            if start is not None:
                ts = (start + timedelta(seconds=i * step_s)).strftime("%Y-%m-%dT%H:%M:%S")
                t = f"<time>{ts}{tz_suffix}</time>"
            pts.append(f'<trkpt lat="{lat}" lon="{lon}"><ele>50</ele>{t}</trkpt>')
            i += 1
        segs.append(f"<trkseg>{''.join(pts)}</trkseg>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>{name}</name><type>cycling</type>{''.join(segs)}</trk></gpx>"
    )


# ----------------------------------------------------------------------------- FIT
def _crc(data: bytes, crc: int = 0) -> int:
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc


def _fit_ts(dt: datetime) -> int:
    return int((dt - FIT_EPOCH).total_seconds())


def _deg_to_semicircles(deg: float) -> int:
    return round(deg * (2**31) / 180.0)


def _definition(local: int, global_num: int, fields: list[tuple[int, int, int]]) -> bytes:
    out = struct.pack("<BBBHB", 0x40 | local, 0, 0, global_num, len(fields))
    for num, size, base in fields:
        out += struct.pack("<BBB", num, size, base)
    return out


def fit_bytes(
    points: list[tuple[float, float]] = LOOP,
    *,
    start: datetime = START,
    step_s: int = 60,
    total_distance_m: float | None = 5000.0,
    sub_sport: int = 7,  # 7 = road, 6 = indoor_cycling
) -> bytes:
    body = b""
    # file_id: type=activity(4), time_created
    body += _definition(0, 0, [(0, 1, 0x00), (4, 4, 0x86)])
    body += struct.pack("<BBI", 0, 4, _fit_ts(start))
    # record: timestamp, position_lat, position_long
    body += _definition(1, 20, [(253, 4, 0x86), (0, 4, 0x85), (1, 4, 0x85)])
    for i, (lon, lat) in enumerate(points):
        ts = _fit_ts(start + timedelta(seconds=i * step_s))
        body += struct.pack("<BIii", 1, ts, _deg_to_semicircles(lat), _deg_to_semicircles(lon))
    # session: timestamp, start_time, total_distance (cm), sport, sub_sport
    body += _definition(
        2, 18, [(253, 4, 0x86), (2, 4, 0x86), (9, 4, 0x86), (5, 1, 0x00), (6, 1, 0x00)]
    )
    dist = 0xFFFFFFFF if total_distance_m is None else round(total_distance_m * 100)
    end_ts = _fit_ts(start + timedelta(seconds=len(points) * step_s))
    body += struct.pack("<BIIIBB", 2, end_ts, _fit_ts(start), dist, 2, sub_sport)

    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(body), b".FIT")
    header += struct.pack("<H", _crc(header))
    data = header + body
    return data + struct.pack("<H", _crc(data))
