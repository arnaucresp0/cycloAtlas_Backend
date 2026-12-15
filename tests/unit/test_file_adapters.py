import gzip
from datetime import UTC, datetime, timedelta

import pytest

from app.geo.tracks import track_length_m
from app.ingestion.adapters.files.parsing import (
    detect_format,
    parse_activity_file,
    parse_fit,
    parse_gpx,
)
from app.ingestion.adapters.files.source import FileUploadSource
from app.ingestion.blobstore import LocalBlobStore, sha256_hex
from app.ingestion.domain import ActivityRef, IngestionError, Source, UnsupportedActivity
from tests.fixtures.builders import LOOP, START, fit_bytes, gpx_text


class TestGpx:
    def test_normalizes_to_canonical_activity(self) -> None:
        a = parse_gpx(gpx_text().encode(), external_id="abc", filename="ride.gpx")
        assert a.source is Source.UPLOAD
        assert a.external_id == "abc"
        assert a.name == "Morning Ride"
        assert a.sport_type == "cycling"
        assert a.start_time == START
        assert a.start_time.tzinfo is UTC
        assert a.elapsed_time_s == (len(LOOP) - 1) * 60
        # GeoJSON axis order: (lon, lat)
        assert a.coordinates[0] == (2.15, 41.364)
        assert len(a.coordinates) == len(LOOP)
        assert a.distance_m == pytest.approx(track_length_m(LOOP))
        assert 4000 < a.distance_m < 6000

    def test_timezone_offsets_are_converted_to_utc(self) -> None:
        a = parse_gpx(gpx_text(tz_suffix="+02:00").encode(), external_id="x")
        assert a.start_time == START - timedelta(hours=2)

    def test_segments_are_concatenated(self) -> None:
        a = parse_gpx(gpx_text(segments=3).encode(), external_id="x")
        assert len(a.coordinates) == len(LOOP)

    def test_route_without_timestamps_is_rejected(self) -> None:
        with pytest.raises(IngestionError, match="no timestamps"):
            parse_gpx(gpx_text(start=None).encode(), external_id="x")

    def test_no_points_is_unsupported(self) -> None:
        with pytest.raises(UnsupportedActivity):
            parse_gpx(gpx_text(points=[]).encode(), external_id="x")

    def test_invalid_and_duplicate_fixes_are_dropped(self) -> None:
        pts = [(0.0, 0.0), LOOP[0], LOOP[0], LOOP[1], (200.0, 41.0), LOOP[2]]
        a = parse_gpx(gpx_text(points=pts).encode(), external_id="x")
        assert a.coordinates == [LOOP[0], LOOP[1], LOOP[2]]

    def test_garbage_is_rejected(self) -> None:
        with pytest.raises(IngestionError):
            parse_gpx(b"<gpx><trk><trkseg><trkpt lat='x'", external_id="x")


class TestFit:
    def test_normalizes_to_canonical_activity(self) -> None:
        a = parse_fit(fit_bytes(), external_id="f1", filename="2026-06-01.fit")
        assert a.external_id == "f1"
        assert a.name == "2026-06-01"
        assert a.sport_type == "cycling"
        assert a.start_time == START
        assert a.distance_m == pytest.approx(5000.0)  # device distance wins when present
        assert len(a.coordinates) == len(LOOP)
        for (lon, lat), (elon, elat) in zip(a.coordinates, LOOP, strict=True):
            assert lon == pytest.approx(elon, abs=1e-6)
            assert lat == pytest.approx(elat, abs=1e-6)

    def test_distance_falls_back_to_track_length(self) -> None:
        a = parse_fit(fit_bytes(total_distance_m=None), external_id="f1")
        assert a.distance_m == pytest.approx(track_length_m(LOOP), rel=1e-4)

    def test_indoor_ride_is_unsupported(self) -> None:
        with pytest.raises(UnsupportedActivity, match="indoor"):
            parse_fit(fit_bytes(sub_sport=6), external_id="f1")

    def test_no_gps_is_unsupported(self) -> None:
        with pytest.raises(UnsupportedActivity):
            parse_fit(fit_bytes(points=[]), external_id="f1")


class TestDispatch:
    def test_detects_formats(self) -> None:
        assert detect_format(fit_bytes()) == "fit"
        assert detect_format(b"\xef\xbb\xbf\n" + gpx_text().encode()) == "gpx"
        with pytest.raises(IngestionError, match="unrecognized"):
            detect_format(b"hello world")

    @pytest.mark.parametrize("raw", [gpx_text().encode(), fit_bytes()])
    def test_gzipped_files_are_supported(self, raw: bytes) -> None:
        a = parse_activity_file(gzip.compress(raw), external_id="z")
        assert a.start_time == START


async def test_file_upload_source_reads_blob(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = LocalBlobStore(tmp_path)
    data = fit_bytes()
    digest = sha256_hex(data)
    await store.put(f"uploads/u/{digest}", data)

    source = FileUploadSource(store)
    a = await source.fetch(
        ActivityRef(
            source=Source.UPLOAD,
            external_id=digest,
            hints={"blob_key": f"uploads/u/{digest}", "filename": "x.fit"},
        )
    )
    assert a.external_id == digest
    assert a.start_time == START

    with pytest.raises(IngestionError, match="no longer available"):
        await source.fetch(
            ActivityRef(source=Source.UPLOAD, external_id="y", hints={"blob_key": "missing"})
        )


async def test_blob_store_delete_is_idempotent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = LocalBlobStore(tmp_path)
    await store.put("uploads/u/k", b"data")
    await store.delete("uploads/u/k")
    await store.delete("uploads/u/k")  # already gone: no error
    with pytest.raises(FileNotFoundError):
        await store.get("uploads/u/k")


async def test_blob_store_rejects_path_traversal(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError, match="escapes"):
        await LocalBlobStore(tmp_path).put("../evil", b"x")


def test_upload_source_cannot_list() -> None:
    with pytest.raises(NotImplementedError):
        FileUploadSource(LocalBlobStore(__import__("pathlib").Path("."))).list_recent()


def test_naive_start_time_is_rejected() -> None:
    from app.ingestion.domain import CanonicalActivity

    with pytest.raises(ValueError, match="timezone-aware"):
        CanonicalActivity.build(
            source=Source.UPLOAD,
            external_id="x",
            start_time=datetime(2026, 1, 1),
            coordinates=LOOP,
        )
