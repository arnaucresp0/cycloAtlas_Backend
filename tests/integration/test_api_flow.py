from datetime import timedelta

import pytest

from tests.fixtures.builders import LOOP, START, fit_bytes, gpx_text
from tests.integration.conftest import Harness

pytestmark = pytest.mark.integration


async def test_health(harness: Harness) -> None:
    r = await harness.client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": True, "redis": True}


async def test_endpoints_require_auth(harness: Harness) -> None:
    for path in ("/api/v1/activities", "/api/v1/ingestion-jobs", "/api/v1/users/me"):
        assert (await harness.client.get(path)).status_code == 401


async def test_upload_ingest_list_and_geojson(harness: Harness) -> None:
    c = harness.client
    auth = await harness.register_and_login()

    r = await c.post(
        "/api/v1/activities/uploads",
        headers=auth,
        files=[("files", ("ride.gpx", gpx_text().encode(), "application/gpx+xml"))],
    )
    assert r.status_code == 202, r.text
    job = r.json()["jobs"][0]
    assert job["status"] == "queued"

    await harness.drain_queue()

    job = (await c.get(f"/api/v1/ingestion-jobs/{job['id']}", headers=auth)).json()
    assert job["status"] == "succeeded", job
    assert job["outcome"] == "created"

    page = (await c.get("/api/v1/activities", headers=auth)).json()
    assert len(page["items"]) == 1
    assert page["next_cursor"] is None

    feat = (await c.get(f"/api/v1/activities/{job['activity_id']}", headers=auth)).json()
    assert feat["type"] == "Feature"
    assert feat["geometry"]["type"] == "LineString"
    assert [tuple(p) for p in feat["geometry"]["coordinates"]] == LOOP
    assert feat["properties"]["source"] == "upload"


async def test_reupload_and_cross_format_duplicate(harness: Harness) -> None:
    c = harness.client
    auth = await harness.register_and_login()
    gpx = ("files", ("a.gpx", gpx_text().encode(), "application/gpx+xml"))

    await c.post("/api/v1/activities/uploads", headers=auth, files=[gpx])
    await harness.drain_queue()
    # Same file again -> same (source, external_id) -> no-op.
    r = await c.post("/api/v1/activities/uploads", headers=auth, files=[gpx])
    await harness.drain_queue()
    again = await c.get(f"/api/v1/ingestion-jobs/{r.json()['jobs'][0]['id']}", headers=auth)
    assert again.json()["outcome"] == "already_imported"

    # Same ride as FIT (different bytes, different external_id) -> dropped, file deleted.
    fit = ("files", ("a.fit", fit_bytes(total_distance_m=None), "application/octet-stream"))
    r = await c.post("/api/v1/activities/uploads", headers=auth, files=[fit])
    await harness.drain_queue()
    dup = (await c.get(f"/api/v1/ingestion-jobs/{r.json()['jobs'][0]['id']}", headers=auth)).json()
    assert dup["outcome"] == "duplicate", dup
    assert dup["result"]["duplicate_of"] == dup["activity_id"]
    assert len((await c.get("/api/v1/activities", headers=auth)).json()["items"]) == 1
    assert len(harness.stored_upload_files()) == 1  # only the kept GPX


async def test_users_cannot_see_each_others_data(harness: Harness) -> None:
    c = harness.client
    alice = await harness.register_and_login()
    bob = await harness.register_and_login()

    r = await c.post(
        "/api/v1/activities/uploads",
        headers=alice,
        files=[("files", ("a.gpx", gpx_text().encode(), "application/gpx+xml"))],
    )
    job_id = r.json()["jobs"][0]["id"]
    await harness.drain_queue()
    activity_id = (await c.get(f"/api/v1/ingestion-jobs/{job_id}", headers=alice)).json()[
        "activity_id"
    ]

    assert (await c.get(f"/api/v1/activities/{activity_id}", headers=bob)).status_code == 404
    assert (await c.get(f"/api/v1/ingestion-jobs/{job_id}", headers=bob)).status_code == 404
    assert (await c.get("/api/v1/activities", headers=bob)).json()["items"] == []
    # Bob uploading the identical file gets his own activity, not "already imported".
    r = await c.post(
        "/api/v1/activities/uploads",
        headers=bob,
        files=[("files", ("a.gpx", gpx_text().encode(), "application/gpx+xml"))],
    )
    await harness.drain_queue()
    bob_job = await c.get(f"/api/v1/ingestion-jobs/{r.json()['jobs'][0]['id']}", headers=bob)
    assert bob_job.json()["outcome"] == "created"


async def test_pagination(harness: Harness) -> None:
    c = harness.client
    auth = await harness.register_and_login()
    files = [
        (
            "files",
            (f"r{i}.gpx", gpx_text(name=f"r{i}", start=START + timedelta(days=i)).encode(), "x"),
        )
        for i in range(5)
    ]
    await c.post("/api/v1/activities/uploads", headers=auth, files=files)
    await harness.drain_queue()

    seen, cursor = [], None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await c.get("/api/v1/activities", headers=auth, params=params)).json()
        seen += [a["name"] for a in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == ["r4", "r3", "r2", "r1", "r0"]


async def test_bad_file_fails_job_cleanly(harness: Harness) -> None:
    c = harness.client
    auth = await harness.register_and_login()
    r = await c.post(
        "/api/v1/activities/uploads",
        headers=auth,
        files=[("files", ("x.gpx", b"not a gpx", "text/plain"))],
    )
    await harness.drain_queue()
    job = (await c.get(f"/api/v1/ingestion-jobs/{r.json()['jobs'][0]['id']}", headers=auth)).json()
    assert job["status"] == "failed"
    assert "unrecognized" in job["error"]
    assert harness.stored_upload_files() == []  # invalid file is not kept
