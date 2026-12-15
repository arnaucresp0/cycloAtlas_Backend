# Cycling Atlas: backend

The API and worker for Cycling Atlas, a private cycling app that imports a user's outdoor
rides and computes a personal coverage map and statistics. The frontend lives in a
separate repo (`cycling-atlas-web`).

The app is a modular monolith: one FastAPI app and one arq worker, sharing one codebase,
PostgreSQL + PostGIS and Redis. It is multi-user from day one. Running it single-user is
a setting (`REGISTRATION_OPEN=false`), not a different code path.

## Quick start (Docker)

```bash
cp .env.example .env
# Set JWT_SECRET and TOKEN_ENCRYPTION_KEY (generation commands are in the file).
docker compose up --build
```

| Service    | What it does                                                   |
|------------|----------------------------------------------------------------|
| `postgis`  | PostgreSQL 16 + PostGIS 3.4 on `localhost:5432` (`atlas`/`atlas`) |
| `redis`    | Job queue on `localhost:6379`                                  |
| `migrate`  | One-shot `alembic upgrade head`. `api` and `worker` wait for it |
| `api`      | FastAPI on <http://localhost:8000>, auto-reloads on code changes |
| `worker`   | arq worker, restarts on code changes                           |

- Interactive docs: <http://localhost:8000/api/v1/docs>
- OpenAPI schema (for frontend codegen): <http://localhost:8000/api/v1/openapi.json>

### Try it

```bash
API=http://localhost:8000/api/v1

# While REGISTRATION_OPEN=false, only the first account can be created.
curl -s -X POST $API/auth/register -H 'content-type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}'
TOKEN=$(curl -s -X POST $API/auth/login -H 'content-type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}' | jq -r .access_token)

# Upload one or more GPX/FIT files (.gz is accepted too). Returns 202 + one job per file.
curl -s -X POST $API/activities/uploads -H "Authorization: Bearer $TOKEN" \
  -F files=@ride1.fit -F files=@ride2.gpx

curl -s $API/ingestion-jobs -H "Authorization: Bearer $TOKEN"        # job status
curl -s "$API/activities?limit=20" -H "Authorization: Bearer $TOKEN" # paginated list
curl -s $API/activities/<id> -H "Authorization: Bearer $TOKEN"       # GeoJSON Feature
```

### Strava

1. Create an API application at <https://www.strava.com/settings/api>. Set its
   *Authorization Callback Domain* to the host of `STRAVA_REDIRECT_URI` (`localhost` in
   dev).
2. Put `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET` and `TOKEN_ENCRYPTION_KEY` in `.env`.
3. Connect an account:
   - `GET /integrations/strava/authorize-url` returns the URL to send the browser to.
   - Strava redirects to `STRAVA_REDIRECT_URI` (a frontend route) with `code` and
     `state`. The frontend posts both to `POST /integrations/strava/exchange`.
   - `POST /integrations/strava/sync` (optional body `{"after": "...", "limit": 30}`)
     queues a sync job. That job lists recent rides and queues one import job per new
     ride.

   Without a frontend, open the authorize URL by hand, copy `code` and `state` from the
   redirect URL, and post them yourself.

## Local development without Docker for the app

Run only the infrastructure in Docker and the Python processes on the host:

```bash
docker compose up -d postgis redis
uv sync                                  # Python 3.12; creates .venv
uv run alembic upgrade head
uv run uvicorn app.main:app --reload     # terminal 1
uv run arq app.worker.WorkerSettings     # terminal 2
```

## Quality checks

```bash
uv run ruff format . && uv run ruff check .   # format + lint
uv run mypy app                               # strict type checking
uv run pytest                                 # unit tests (integration tests skip)

# Integration tests run against a real PostGIS. They wipe and re-migrate the
# atlas_test database, which compose creates on first start.
TEST_DATABASE_URL=postgresql+asyncpg://atlas:atlas@localhost:5432/atlas_test uv run pytest

uv run pre-commit install                     # optional: run the checks on each commit
```

CI (`.github/workflows/ci.yml`) runs every check, including the integration tests, with
a PostGIS service container.

## Architecture

```
app/
  main.py               app factory, lifespan (engine, redis pool, http client)
  worker.py             arq WorkerSettings: run_ingestion_job + stale-job sweeper cron
  models.py             imports every ORM model (Alembic's target metadata)
  core/                 config, db base, security (argon2, JWT, Fernet), pagination,
                        per-user scoping
  api/                  v1 router aggregation, shared dependencies, health
  auth/                 register / login
  users/                user model, /users/me
  activities/           Activity model, scoped repository, list + GeoJSON endpoints
  ingestion/
    domain.py           Source, ActivityRef, CanonicalActivity, error taxonomy
    dedup.py            RideSignature: content fingerprint + tolerance matching
    pipeline.py         fetch -> normalize -> dedup -> store (source-agnostic)
    runner.py           executes one ingestion_job row (claim, dispatch, outcome)
    queue.py            enqueue helper used by every producer
    blobstore.py        raw upload storage (local disk now, S3 later)
    router.py           upload endpoint, job status endpoints
    adapters/
      base.py           ActivitySource interface
      registry.py       (source, user) -> adapter instance
      files/            GPX + FIT parsing (gpxpy, fitdecode)
      strava/           OAuth2 client + activity/stream fetch
      garmin/           stub that implements the interface
  integrations/         provider_connection model (encrypted tokens), Strava OAuth endpoints
  geo/                  pure geometry helpers; the coverage-area pipeline goes here next
```

### Source adapters and the canonical activity

Every provider implements `ActivitySource` (`fetch(ref)`, plus `list_recent()` for
providers you pull from). Each adapter turns provider data into a `CanonicalActivity`:

- a LineString in EPSG:4326, with `(lon, lat)` coordinate order
- start time in UTC
- distance in metres
- `source` and `external_id`
- optional name, sport type and elapsed time

Storage, dedup and the API never see provider-specific data. `source` is stored as plain
text rather than a Postgres enum. Adding a provider therefore needs a new `Source` value,
a new adapter module and one branch in `registry.py`, with no migration.

### Ingestion is always async

Nothing parses files or calls a provider inside a request. Every producer follows the
same steps:

1. Insert an `ingestion_job` row (`file_upload`, `provider_activity` or `provider_sync`).
2. Commit.
3. Call `enqueue_ingestion(job_id)`.

The worker claims the row atomically (`queued` → `running`), so a duplicate enqueue does
nothing. It then runs the pipeline and records `status` and `outcome` (`created`,
`duplicate`, `already_imported`, `skipped` or `synced`). The result depends on the error:

- Transient provider errors (Strava 429 or 5xx, network failures) are retried with a
  delay, up to 6 attempts.
- Permanent errors fail the job with a readable message.
- Out-of-scope activities (indoor rides, runs, activities without GPS) succeed with
  outcome `skipped`.

A cron job re-queues jobs whose enqueue was lost or whose worker died.

The future Strava webhook and Garmin ping/pull handlers only need to create a
`provider_activity` job with an `ActivityRef` and enqueue it. The rest of the path already
exists.

### Dedup

- **Same provider object:** `(user_id, source, external_id)` is unique. Re-uploading the
  same file (whose `external_id` is its SHA-256) or re-syncing the same Strava activity
  returns `already_imported` without fetching anything.
- **Same ride from a different source:** each activity stores a fingerprint, a SHA-256 of
  its rounded start minute, distance (in 500 m steps) and start/end points (3 decimals).
  This gives a fast indexed exact match. Rounding cannot catch values on either side of a
  rounding boundary, so candidates in a ±3 minute window are also compared with
  tolerances: start time ±2 min, distance ±3% or ±300 m, endpoints within 250 m. A match
  is **dropped**: nothing is stored, and the job ends with outcome `duplicate` and
  `activity_id` pointing at the ride that was kept. The job also records the provider's
  `external_id`, so a later sync skips that object without calling the provider again.
  Uploaded files that don't become an activity (duplicate, skipped or invalid) are
  deleted.
- **Same route, different day:** this is a new ride, not a duplicate. It is stored and
  adds its distance. Coverage area is a union, so it doesn't grow.

### Multi-user scoping

All reads and writes of user-owned tables go through `UserScopedRepository(session,
user_id)`. It adds `WHERE user_id = :me` to every select and refuses to write rows owned
by someone else. The few queries that are not per-user are named `*_unscoped` (the worker
loading a job before it knows the owner, and the sweeper).

Users get 404, not 403, for other users' resources, so the API does not reveal that they
exist. Provider OAuth tokens are encrypted at rest with Fernet (`TOKEN_ENCRYPTION_KEY`).

### API conventions

- Everything is under `/api/v1`.
- Auth is a bearer JWT (`POST /auth/login`).
- List endpoints use keyset pagination: `?limit=&cursor=` returns
  `{items, next_cursor}`. Cursors are opaque.
- operationIds are `<tag>_<function>`, for example `activities_list_activities`, so
  generated client method names stay readable.

## Roadmap and known gaps

- **Phase 1, geo compute:** the combined enclosed-area job (simplify at about 15 m, node,
  polygonize, drop slivers, union), total distance and country passage stats. These will
  run as worker jobs and write per-user result tables.
- **Multi-segment tracks:** a GPX with several segments is concatenated into one
  LineString. A segment gap (GPS off, train ride) therefore becomes a straight line, and
  that line could close a false loop. Before area compute this should either split at
  large gaps or keep a MultiLineString.
- **Strava:** webhooks (`provider_activity` jobs, ready to use), calling `/deauthorize` on
  disconnect, and more care with the rate-limit budget for large backfills.
- **Garmin:** implement the stub (see the module docstring for the plan).
- **Auth before public launch:** refresh tokens, login rate limiting, email verification
  and password reset.
- **Uploads:** move `LocalBlobStore` to S3-compatible storage when the API and worker no
  longer share a disk.
