from datetime import timedelta

from app.ingestion.dedup import RideSignature, find_duplicate
from app.ingestion.domain import CanonicalActivity, Source
from tests.fixtures.builders import LOOP, START


def _activity(source: Source = Source.UPLOAD, **overrides) -> CanonicalActivity:  # type: ignore[no-untyped-def]
    fields = {
        "source": source,
        "external_id": "x",
        "start_time": START,
        "distance_m": 5000.0,
        "coordinates": LOOP,
    } | overrides
    return CanonicalActivity(**fields)


def _shift(coords, dlon=0.0, dlat=0.0):  # type: ignore[no-untyped-def]
    return [(lon + dlon, lat + dlat) for lon, lat in coords]


def test_fingerprint_is_stable_and_provider_agnostic() -> None:
    fit_upload = RideSignature.of(_activity(Source.UPLOAD, external_id="sha"))
    strava = RideSignature.of(_activity(Source.STRAVA, external_id="123"))
    assert fit_upload.fingerprint() == strava.fingerprint()
    assert len(fit_upload.fingerprint()) == 64


def test_same_ride_from_two_sources_with_small_differences_is_a_duplicate() -> None:
    # Strava smooths distance and may trim the first/last seconds of the track.
    upload = RideSignature.of(_activity(Source.UPLOAD))
    strava = RideSignature.of(
        _activity(
            Source.STRAVA,
            start_time=START + timedelta(seconds=7),
            distance_m=5000.0 * 0.985,
            coordinates=_shift(LOOP, dlon=0.0004),  # ~33 m east
        )
    )
    assert upload.matches(strava)
    assert strava.matches(upload)
    assert find_duplicate(strava, [("upload-id", upload)]) == "upload-id"


def test_rounding_boundary_is_caught_by_tolerance() -> None:
    # 07:30:59 vs 07:31:01 land in different minute buckets -> different fingerprints,
    # but they are obviously the same ride.
    a = RideSignature.of(_activity(start_time=START + timedelta(seconds=59)))
    b = RideSignature.of(_activity(start_time=START + timedelta(seconds=61)))
    assert a.fingerprint() != b.fingerprint()
    assert find_duplicate(b, [(1, a)]) == 1


def test_different_rides_are_not_duplicates() -> None:
    base = RideSignature.of(_activity())
    later_same_route = RideSignature.of(_activity(start_time=START + timedelta(hours=3)))
    much_longer = RideSignature.of(_activity(distance_m=8000.0))
    elsewhere = RideSignature.of(_activity(coordinates=_shift(LOOP, dlat=0.01)))  # ~1.1 km
    for other in (later_same_route, much_longer, elsewhere):
        assert not base.matches(other)
    assert find_duplicate(base, [(1, later_same_route), (2, much_longer), (3, elsewhere)]) is None


def test_exact_fingerprint_wins_over_earlier_fuzzy_candidate() -> None:
    new = RideSignature.of(_activity())
    fuzzy = RideSignature.of(_activity(start_time=START + timedelta(seconds=90)))
    exact = RideSignature.of(_activity())
    assert find_duplicate(new, [("fuzzy", fuzzy), ("exact", exact)]) == "exact"


def test_short_rides_use_absolute_distance_tolerance() -> None:
    a = RideSignature.of(_activity(distance_m=1000.0))
    b = RideSignature.of(_activity(distance_m=1250.0))  # 25% off, but within 300 m
    assert a.matches(b)
