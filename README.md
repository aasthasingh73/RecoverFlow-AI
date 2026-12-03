# RecoverFlow AI
Agentic Production Job Triage, Recovery & Escalation Assistant

An AI-assisted backend that investigates failed or stalled batch-processing jobs, maps incidents to documented operational procedures, performs only authorized recovery actions, verifies their outcome, and escalates unresolved issues with supporting evidence.

Backend foundation for investigating **synthetic** batch-job failures. Python 3.11+, FastAPI, PostgreSQL, SQLAlchemy 2.x and Pydantic. All incident data is fabricated; no proprietary Goldman Sachs data is used.

Task 1 stores jobs and pending investigations. It does **not** implement an AI agent, LLM calls, a job simulator/executor, recovery execution, report generation, or a background worker. Pending investigations remain pending until a future implementation processes them.

## Directory structure

```text
app/
  config.py             Environment and .env settings
  database.py           Engine, declarative base, request-scoped sessions
  models.py             Three SQLAlchemy tables and status enums
  schemas.py            API request/response models
  main.py               FastAPI application factory and four endpoints
  catalog.py            Typed JSON loaders and insert-only fixture seeding
  cli.py                Explicit init-db and seed commands
  data/
    incidents/          Four deterministic synthetic incident JSON files
    runbooks/           Version-controlled recovery policies (data only)
tests/
  conftest.py            SQLite default; optional isolated PostgreSQL schemas
  test_api.py            Endpoints, validation, persistence, no recovery side effects
  test_catalog_and_database.py  Fixtures, policies, constraints, configuration
.env.example             Local configuration template; no real credentials
compose.yaml             Optional local PostgreSQL 16 with persistent volume
pyproject.toml           Dependencies and pytest configuration
uv.lock                  Resolved dependency versions
```

## Setup and run

Run commands from the repository root. Install Python 3.11+ and either [uv](https://docs.astral.sh/uv/) or pip. Docker with Compose is optional if you already have PostgreSQL.

Using uv (uses `.python-version` and `uv.lock`):

```bash
uv sync --locked --extra dev
source .venv/bin/activate
cp .env.example .env
```

Alternatively, using an installed Python 3.11+ with pip (resolves versions from `pyproject.toml` rather than the uv lock):

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp .env.example .env
```

Edit `.env`: replace the placeholder `POSTGRES_PASSWORD` and update the password in `DATABASE_URL` to match. URL-encode special characters in the URL. The `DATABASE_URL` driver must be `postgresql+psycopg://`. Settings read environment variables first, then `.env`; no embedded default database credentials are provided. For an existing PostgreSQL server, set its connection URL and skip the Compose command.

```bash
docker compose up -d --wait postgres
python -m app.cli init-db
python -m app.cli seed
uvicorn app.main:create_app --factory --reload
```

Open <http://127.0.0.1:8000/docs> for interactive API documentation. `init-db` creates missing tables and preserves existing ones; it is **not** a migration system and will not alter existing columns. Add migrations when the schema first evolves. `seed` inserts only missing fixture IDs, preserving any modified existing jobs. Both commands are explicit: API startup does not create tables or seed data.

```bash
docker compose stop postgres
```

Compose persists data in a named volume. Its PostgreSQL initialization variables apply only to a new volume; changing `.env` later does not change an existing database's password. The API runs locally and has no authentication in this foundation.

## Database schema

All tables use UUID primary keys. PostgreSQL stores structured fields as JSONB and timestamps with time zones. Foreign keys restrict deletion of referenced evidence; indexes cover both foreign keys. Status columns have database CHECK constraints.

| Table | Columns and purpose |
| --- | --- |
| `jobs` | `id`, `name`, `status`, nullable `failure_details`, structured `logs`, `created_at`, `updated_at` |
| `investigations` | `id`, `job_id` → jobs, `status`, structured `findings`, nullable structured `final_report`, `created_at`, `updated_at` |
| `recovery_attempts` | `id`, `investigation_id` → investigations, `approved_action`, `runbook_id`, `runbook_version`, `authorization_evidence`, `outcome`, nullable `outcome_details` and `verification_results`, `created_at`, nullable `completed_at` |

Jobs have status `pending`, `running`, `succeeded`, or `failed`. Investigations have status `pending`, `investigating`, `recovered`, or `escalated`. Recovery outcomes are `pending`, `succeeded`, or `failed`. One job can have multiple investigations; an investigation can have multiple recovery-attempt records. Task 1 only creates pending investigations; the other states and recovery table are storage foundations for later work.

Logs include stable IDs, UTC timestamps, level, event, message and structured details. Future findings/reports can reference log IDs. Recovery records can retain the policy ID/version, precondition evidence and verification evidence. JSON fields are intentionally flexible; future recovery code must validate authorization and evidence before writing an attempt. The database does not itself authorize actions or enforce state transitions. With SQLAlchemy, replace JSON values when updating them; nested in-place mutations are not tracked automatically.

## API

| Endpoint | Behavior |
| --- | --- |
| `GET /health` | `200` with `{"status":"ok","database":"ok"}` after `SELECT 1`; `503` if the database is unavailable. This checks connectivity, not table initialization. |
| `GET /jobs/{job_id}` | `200` with job status, failure details and logs; `404` for a missing UUID. |
| `POST /investigations` | Accepts only `{"job_id":"<UUID>"}`. Stores and returns a pending investigation with `201`; `404` for missing job, `409` for a job that is not failed. Repeated requests create separate investigations. |
| `GET /investigations/{investigation_id}` | `200` with status, findings, report and recovery-attempt evidence; `404` for a missing UUID. |

Malformed UUIDs or invalid bodies return `422`. Unknown POST fields are rejected. No endpoint executes recovery or processes investigations.

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/jobs/00000000-0000-4000-8000-000000000001
curl -X POST http://127.0.0.1:8000/investigations \
  -H 'Content-Type: application/json' \
  -d '{"job_id":"00000000-0000-4000-8000-000000000001"}'
# Replace <investigation_id> with the ID from the POST response:
curl 'http://127.0.0.1:8000/investigations/<investigation_id>'
```

## Synthetic incidents and runbooks

| Scenario | Job UUID suffix | Evidence and expected future outcome |
| --- | --- | --- |
| A | `000000000001` | Confirmed stale workspace lock, no active worker, validated input. Authorized bounded cleanup/retry would succeed and pass output verification. |
| B | `000000000002` | Same eligible lock failure, plus intermittent storage warnings. Cleanup would succeed but retry would fail; verification fails and escalation is required. |
| C | `000000000003` | Required input field missing. No recovery actions authorized; manual correction and escalation required. |
| D | `000000000004` | Worker lost without exit diagnostics. Evidence gaps remain; no recovery actions authorized. |

The full IDs have prefix `00000000-0000-4000-8000-`. Every fixture starts failed. `expected_resolution` is deterministic test/simulator specification kept in the fixture file; it is **not** seeded as a finding, report, job evidence, or completed recovery. No simulator runs yet.

Three versioned JSON runbooks cover stale locks, invalid input and unknown failure. The stale-lock policy authorizes one logical `cleanup_workspace_and_retry` action, scoped to a synthetic job workspace. Every precondition must have evidence: failed status, matching error code, synthetic data, confirmed stale lock, no active workers, valid input and zero previous recovery attempts. A missing precondition, failed action, failed output verification, prohibited recovery or unmatched error requires escalation. Runbooks contain declarative data, not shell commands. Loading a runbook does not authorize or execute anything; enforcement belongs in the future recovery implementation.

## Tests

With `.venv` activated:

```bash
python -m pytest -q
```

The default suite uses a fresh in-memory SQLite database per test with foreign keys enabled. It needs neither `.env` nor a running PostgreSQL server and cannot touch the configured application database. It tests API behavior, stored evidence, all four fixtures, runbook bounds, idempotent seeding, constraints and environment configuration. PostgreSQL DDL compilation is checked, but SQLite tests alone do not establish PostgreSQL runtime compatibility.

To run the same tests against PostgreSQL, create a **separate** test database with a role allowed to create schemas. With the local Compose service running:

```bash
docker compose exec postgres sh -c 'createdb -U "$POSTGRES_USER" recoverflow_test'
export TEST_DATABASE_URL='postgresql+psycopg://recoverflow:YOUR_URL_ENCODED_LOCAL_PASSWORD@localhost:5432/recoverflow_test'
python -m pytest -q --postgres
```

Use your configured role and port in `TEST_DATABASE_URL`. Each test creates a unique `test_<uuid>` schema and drops only that schema in teardown. `--postgres` fails if the connection variable is missing or unavailable; it never silently substitutes SQLite. If the test database already exists, skip `createdb`.
