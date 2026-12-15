"""Cross-source duplicate detection.

Two layers:
1. `(user, source, external_id)` is unique in the DB: the same provider object is never
   imported twice (re-syncs and re-uploads short-circuit).
2. Content fingerprint: the same physical ride recorded once but imported from two
   providers (e.g. a Garmin FIT upload and its Strava copy) is detected by comparing a
   `RideSignature` (start time, distance, start/end point).

The fingerprint is a hash of *rounded* values, so it gives a cheap indexed exact match;
values right on a rounding boundary would hash differently, so `matches()` adds a
tolerance comparison over candidates found by start-time window.
"""

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.geo.tracks import Coord, haversine_m
from app.ingestion.domain import CanonicalActivity

# Rounding for the exact fingerprint.
FP_TIME_BUCKET_S = 60
FP_DISTANCE_BUCKET_M = 500
FP_COORD_DECIMALS = 3  # ~100 m

# Tolerances for the fuzzy comparison.
START_TIME_TOLERANCE = timedelta(seconds=120)
DISTANCE_TOLERANCE_REL = 0.03
DISTANCE_TOLERANCE_ABS_M = 300.0
ENDPOINT_TOLERANCE_M = 250.0


@dataclass(frozen=True, slots=True)
class RideSignature:
    start_time: datetime
    distance_m: float
    start_point: Coord
    end_point: Coord

    @classmethod
    def of(cls, activity: CanonicalActivity) -> "RideSignature":
        return cls(
            activity.start_time, activity.distance_m, activity.start_point, activity.end_point
        )

    def fingerprint(self) -> str:
        bucket = math.floor(self.start_time.timestamp() / FP_TIME_BUCKET_S)
        dist = round(self.distance_m / FP_DISTANCE_BUCKET_M)

        def pt(c: Coord) -> str:
            return f"{round(c[0], FP_COORD_DECIMALS):.3f},{round(c[1], FP_COORD_DECIMALS):.3f}"

        raw = f"v1|{bucket}|{dist}|{pt(self.start_point)}|{pt(self.end_point)}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def matches(self, other: "RideSignature") -> bool:
        """True if both signatures very probably describe the same physical ride."""
        if abs(self.start_time - other.start_time) > START_TIME_TOLERANCE:
            return False
        tol = max(DISTANCE_TOLERANCE_ABS_M, DISTANCE_TOLERANCE_REL * max(self.distance_m, 1.0))
        if abs(self.distance_m - other.distance_m) > tol:
            return False
        return (
            haversine_m(self.start_point, other.start_point) <= ENDPOINT_TOLERANCE_M
            and haversine_m(self.end_point, other.end_point) <= ENDPOINT_TOLERANCE_M
        )


def find_duplicate[K](new: RideSignature, candidates: list[tuple[K, RideSignature]]) -> K | None:
    """Return the key of the first candidate that is the same ride as `new`, if any.

    An exact fingerprint hit wins; otherwise the tolerance comparison decides.
    """
    fp = new.fingerprint()
    for key, sig in candidates:
        if sig.fingerprint() == fp:
            return key
    for key, sig in candidates:
        if new.matches(sig):
            return key
    return None
