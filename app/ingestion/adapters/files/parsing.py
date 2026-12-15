"""GPX / FIT parsing into `CanonicalActivity`. Pure functions: bytes in, model out."""

import io
import zlib
from datetime import UTC, datetime
from typing import Literal

import fitdecode
import gpxpy
import gpxpy.gpx

from app.geo.tracks import clean_track
from app.ingestion.domain import CanonicalActivity, IngestionError, Source, UnsupportedActivity

FileFormat = Literal["gpx", "fit"]

MAX_DECOMPRESSED_BYTES = 200 * 1024 * 1024
_SEMICIRCLE_TO_DEG = 180.0 / 2**31
_INDOOR_FIT_SUB_SPORTS = {"indoor_cycling", "virtual_activity", "spin", "track_cycling"}


def maybe_gunzip(data: bytes) -> bytes:
    """Transparently decompress `.gpx.gz` / `.fit.gz` (e.g. Strava bulk exports)."""
    if not data.startswith(b"\x1f\x8b"):
        return data
    d = zlib.decompressobj(wbits=31)
    try:
        out = d.decompress(data, MAX_DECOMPRESSED_BYTES)
    except zlib.error as exc:
        raise IngestionError("corrupt gzip data") from exc
    if d.unconsumed_tail:
        raise IngestionError("decompressed file is too large")
    return out


def detect_format(data: bytes) -> FileFormat:
    if len(data) >= 12 and data[8:12] == b".FIT":
        return "fit"
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"<") and b"<gpx" in head:
        return "gpx"
    raise IngestionError("unrecognized file format: expected GPX or FIT")


def parse_activity_file(
    data: bytes, *, external_id: str, filename: str | None = None
) -> CanonicalActivity:
    data = maybe_gunzip(data)
    fmt = detect_format(data)
    if fmt == "fit":
        return parse_fit(data, external_id=external_id, filename=filename)
    return parse_gpx(data, external_id=external_id, filename=filename)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _stem(filename: str | None) -> str | None:
    if not filename:
        return None
    name = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    for ext in (".gz", ".gpx", ".fit"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    return name or None


def _finish(
    *,
    raw_points: list[tuple[float | None, float | None]],
    times: list[datetime],
    external_id: str,
    name: str | None,
    sport_type: str | None,
    distance_m: float | None = None,
    start_time: datetime | None = None,
) -> CanonicalActivity:
    coords = clean_track(raw_points)
    if len(coords) < 2:
        raise UnsupportedActivity("file contains no usable GPS track")
    start = start_time or (min(times) if times else None)
    if start is None:
        raise IngestionError("file has no timestamps (a planned route, not a recorded ride?)")
    elapsed = int((max(times) - min(times)).total_seconds()) if len(times) >= 2 else None
    return CanonicalActivity.build(
        source=Source.UPLOAD,
        external_id=external_id,
        start_time=start,
        distance_m=distance_m,
        coordinates=coords,
        name=name,
        sport_type=sport_type,
        elapsed_time_s=elapsed,
    )


def parse_gpx(data: bytes, *, external_id: str, filename: str | None = None) -> CanonicalActivity:
    try:
        gpx = gpxpy.parse(data.decode("utf-8-sig", errors="replace"))
    except (gpxpy.gpx.GPXException, ValueError) as exc:
        raise IngestionError(f"invalid GPX: {exc}") from exc

    raw: list[tuple[float | None, float | None]] = []
    times: list[datetime] = []
    # Segments are concatenated into a single LineString (the canonical geometry).
    for track in gpx.tracks:
        for segment in track.segments:
            for p in segment.points:
                raw.append((p.longitude, p.latitude))
                if (t := _aware(p.time)) is not None:
                    times.append(t)

    first_track = gpx.tracks[0] if gpx.tracks else None
    return _finish(
        raw_points=raw,
        times=times,
        external_id=external_id,
        name=(first_track.name if first_track else None) or gpx.name or _stem(filename),
        sport_type=first_track.type if first_track else None,
    )


def parse_fit(data: bytes, *, external_id: str, filename: str | None = None) -> CanonicalActivity:
    raw: list[tuple[float | None, float | None]] = []
    times: list[datetime] = []
    session_start: datetime | None = None
    session_distance: float | None = None
    sport: str | None = None
    sub_sport: str | None = None

    try:
        with fitdecode.FitReader(io.BytesIO(data), check_crc=fitdecode.CrcCheck.WARN) as reader:
            for frame in reader:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue
                if frame.name == "record":
                    lat = frame.get_value("position_lat", fallback=None)
                    lon = frame.get_value("position_long", fallback=None)
                    if lat is not None and lon is not None:
                        raw.append((lon * _SEMICIRCLE_TO_DEG, lat * _SEMICIRCLE_TO_DEG))
                    ts = frame.get_value("timestamp", fallback=None)
                    if isinstance(ts, datetime):
                        times.append(_aware(ts))  # type: ignore[arg-type]
                elif frame.name == "session":
                    st = frame.get_value("start_time", fallback=None)
                    if isinstance(st, datetime) and session_start is None:
                        session_start = _aware(st)
                    dist = frame.get_value("total_distance", fallback=None)
                    if isinstance(dist, int | float):
                        session_distance = (session_distance or 0.0) + float(dist)
                    sport = sport or _enum_str(frame.get_value("sport", fallback=None))
                    sub_sport = sub_sport or _enum_str(frame.get_value("sub_sport", fallback=None))
    except fitdecode.FitError as exc:
        raise IngestionError(f"invalid FIT file: {exc}") from exc

    if sub_sport in _INDOOR_FIT_SUB_SPORTS:
        raise UnsupportedActivity(f"indoor activity ({sub_sport})")

    return _finish(
        raw_points=raw,
        times=times,
        external_id=external_id,
        name=_stem(filename),
        sport_type=sport,
        distance_m=session_distance,
        start_time=session_start,
    )


def _enum_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
