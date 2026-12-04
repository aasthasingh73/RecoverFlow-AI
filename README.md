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

## Task 2A: read-only Python investigation tools

`app.tools` provides plain Python functions, with no LLM, worker, or recovery
execution. Existing API behavior, database tables and incident fixtures are unchanged.

```python
from uuid import UUID
from sqlalchemy.orm import Session
from app.tools import get_job_metadata, search_job_logs, get_matching_runbooks

# Supply an existing configured SQLAlchemy engine. No init-db or seed is implicit.
with Session(engine) as session:
    job_id = UUID("00000000-0000-4000-8000-000000000001")
    metadata = get_job_metadata(job_id, session=session)
    evidence = search_job_logs(job_id, "stale", session=session, limit=10, context=1)
    policies = get_matching_runbooks(error_code=metadata["failure_details"]["error_code"])
```

- `get_job_metadata` returns ID, name, status, ISO timestamps and failure details,
  excluding logs. It works for all existing job statuses. `scheduler_metadata` is
  explicitly `None`: Task 1 has no scheduler metadata fields, so the tool does not
  invent deadlines, dependencies, heartbeats or parking reasons.
- `search_job_logs` performs literal, case-insensitive substring matching across
  each entry's structured JSON keys and values, in stored array order. Blank or
  over-500-character queries are rejected. A hit contains `match`, `before` and
  `after`; each reference includes a **1-based array line**, `event_id` (the stored
  log `id`, or `None`) and the original structured `entry`. Lines refer to the
  current stored snapshot, not a source file. Context entries need not match.
  Defaults return 10 hits with one surrounding entry on either side. `limit` is
  1–50, `context` is 0–10 per side, and `offset` is a hit offset from 0–1,000,000.
  `total_matches` and `next_offset` support paging. Overlapping windows may repeat
  references. Irrelevant queries return an empty match list. No query returns all
  logs implicitly. Bounds cover entry counts, not bytes or database memory: the
  existing JSON column must still be loaded and scanned. Large individual entries
  and concurrent log edits need a future storage/snapshot design.
- `get_matching_runbooks` requires an exact `error_code` or `runbook_id`, with an
  optional positive `version`. Multiple selectors combine with AND. Results are
  ordered by ID/version and retain the full catalog policy: error codes, permitted
  actions, scope, evidence preconditions, verification and escalation rules.
  Unknown codes/IDs/versions return `[]`; callers must escalate unmatched cases.
  There is no inferred fallback or authorization. Policies specify required
  evidence; actual job evidence comes from metadata and referenced log entries.
  The catalog currently has one version per ID; without a version selector, every
  matching stored version is returned rather than silently choosing a policy.

Database tools require a caller-owned `session`, suppress autoflush, issue only
SELECTs and never commit or roll back. Reads reflect persisted values rather than
pending ORM edits. Return values are detached JSON-compatible dictionaries/lists;
mutating them does not update database objects. Missing jobs raise
`JobNotFoundError` (`LookupError`); malformed IDs and invalid options raise
`ValueError`. Database and catalog validation errors propagate to the caller.
Use a dedicated read-only database role/session when database-enforced access
control is needed. These functions are not a security boundary around a writable
caller-owned session. No fixture `expected_resolution` is exposed by the tools.

### Future job states: assessment, no schema changes in Task 2A

The current status enum supports `pending`, `running`, `succeeded`, `failed`;
`POST /investigations` intentionally still accepts only failed jobs. Retrieval
works for all four states without relaxing that rule. The failure-only incident
fixtures remain test inputs, not the general job-state model.

The smallest proposed extension is nullable structured scheduler metadata on
`Job`, validated at ingestion, with a scheduler/source identifier, original
scheduler state, observed-at time, fail-after deadline, last heartbeat/progress,
upstream dependency/archive evidence and parking/manual-stage reason as applicable.
Preserve external evidence and timestamps; absence of an archive alone does not
prove failure, and `updated_at` is not a worker heartbeat. A pricing/model failure
can use existing `failed` plus a specific error code and an escalation-only runbook.
No such runbook is added without concrete evidence and policy requirements.

`stale` is preferably a derived condition on a pending/running job based on an
explicit deadline or heartbeat policy and a supplied observation time. Waiting
for an archive and deliberate manual-stage parking must be distinguishable from
failure. Initially record those scheduler states in metadata; if they need to be
first-class lifecycle states, add `waiting`/`parked` to `JobStatus` with a migration
of the existing database CHECK constraint. Do not reinterpret old statuses.

Before admitting non-failed investigations, introduce and test an explicit
eligibility policy (expired fail-after deadline, overdue dependency, intentional
parking, etc.) with timestamped evidence and an investigation trigger/reason.
Keep normal waiting and intentional parking ineligible by default. Read access,
investigation eligibility and recovery authorization must remain separate.
Changing that policy or schema is deferred; no deadline evaluator, state
transition, unpark/cancel action, retry or automatic escalation runs in Task 2A.

## Task 2B: semantic retrieval and preliminary LLM investigation

This opt-in CLI path uses OpenRouter chat completions through the compatible OpenAI SDK,
with local Sentence Transformers embeddings. It does not call OpenAI’s API. API startup and
Task 1/2A endpoints remain unchanged; they do not initialize an LLM or incur API
charges. No job state, recovery attempt, final report or investigation status is
changed by the agent. Only the existing investigation's `findings` list is
appended after output validation. The caller's transaction commits that append.

### Configuration and a controlled real-model smoke test

```bash
uv sync --locked --extra dev
```

Set `OPENROUTER_API_KEY` in the repository-root `.env` or environment; never commit it.
Do not put the key in `.venv/.gitignore` or other generated files. `OPENAI_API_KEY`
is neither required nor used. Chat requests are explicitly pinned to
`https://openrouter.ai/api/v1`, regardless of `OPENAI_BASE_URL`. Keep
`DATABASE_URL` pointed at your intended development/test PostgreSQL database.
Configuration defaults, also shown in `.env.example`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_MODEL` | `nvidia/nemotron-3.5-super-vl:free` | Free OpenRouter model with tools, tool choice and structured outputs |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Local CPU model for documents and queries |
| `EMBEDDING_MODEL_CACHE_DIR` | `.cache/sentence-transformers` | Ignored downloaded model weights |
| `EMBEDDING_LOCAL_FILES_ONLY` | `false` | Allow initial download; cached weights are preferred even when false |
| `LLM_TIMEOUT_SECONDS` | `30` | Per-request timeout; automatic SDK retries disabled |
| `INVESTIGATION_TIMEOUT_SECONDS` | `180` | Overall investigation request/time budget |
| `EMBEDDING_CACHE_DIR` | `.cache/runbook-embeddings` | Ignored local document-vector cache |
| `RAG_MIN_SIMILARITY` | `0.3` | Minimum cosine similarity; configurable, not calibrated yet |

Use an **existing investigation UUID**. If needed, create a pending investigation
through the existing `POST /investigations` endpoint for a seeded synthetic failed
job, then take its returned ID. The CLI never seeds data or creates investigations:

```bash
uv run python -m app.cli investigate <existing-investigation-uuid>
```

For one controlled smoke test, use synthetic scenario A in a development database
and run that command once. Read `GET /investigations/<id>` afterward and check:

- A new `preliminary_llm_diagnosis` finding contains validated `result`, model and
  embedding model, threshold, token usage, tool trace/count, and bounded evidence sources.
- `result` has a diagnosis, exact proposed action ID or `ESCALATE`, runbook
  ID/version (nullable together), evidence references, uncertainty and next steps.
- Every citation refers to a retrieved metadata field, current log entry or
  versioned runbook section. No future fixture outcome is used.
- `execution_authorized` is false, existing findings remain, status stays pending,
  and job/recovery/final-report data remains unchanged. ESCALATE is a proposal;
  it does not change the investigation lifecycle or dispatch a notification.

Real runs send selected job metadata, bounded log evidence and retrieved runbook
sections to OpenRouter and its model provider. Embedding inference happens locally;
no text is sent to an embedding API. The configured free model and its active
NVIDIA endpoint were checked against OpenRouter's public model/endpoints catalog
on December 4, 2026: prompt/completion pricing was zero, with tools, tool choice,
response format and structured outputs supported. The request requires supported
parameters and zero-priced routing, so it will fail rather than silently use a
paid endpoint. No automatic paid/model fallback is configured. Model availability,
rate limits and capabilities can change; choose another compatible free model with
`LLM_MODEL` if needed. Reasoning is explicitly disabled to preserve the 2,000-token
response budget. Parallel calls are rejected by the agent; the unsupported
`parallel_tool_calls` request parameter is omitted for this provider.

See the [selected model](https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free),
[OpenRouter tool calling](https://openrouter.ai/docs/guides/features/tool-calling)
and [structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs).
The provider's free endpoint has its own data-use terms; use synthetic incidents
for the smoke test.

`app/embeddings.py` lazily loads MiniLM on CPU with remote code disabled and
safetensors weights. The first load downloads the model once into the ignored
cache; later processes use cached files without Hub requests. CLI startup warms
the local model before the bounded investigation deadline starts. You can warm it
without an OpenRouter key:

```bash
uv run python -c 'from app.embeddings import LocalEmbeddings; LocalEmbeddings().load()'
```

After download, set `EMBEDDING_LOCAL_FILES_ONLY=true` for strict offline loading.
MiniLM produces 384-dimensional normalized vectors, with a 256-token input limit;
the current runbook sections fit that limit. The cosine index and content/model/
runbook-version cache keys are unchanged. Local embeddings incur no embedding API
charges. Provider `embedding_tokens` remains zero (not a count of local tokenizer
work). Usage records retain chat prompt/completion tokens and provider-reported
`cost_usd` when supplied. Free-provider capacity and output quality are not
guaranteed. Ordinary tests use mocks and make no paid API calls.

### Retrieval, bounds and validation

`app/rag.py` converts each runbook into an overview/escalation section and an
individual section for each permitted action, including scope, evidence
preconditions, limits, verification and failure behavior. Every section retains
runbook ID, version, section name and exact source text. Source references look
like `stale-workspace-lock@1:action-0`. Unit-normalized vectors are ranked by cosine
similarity with deterministic reference ordering for ties and a minimum score.
Document cache keys include embedding model and complete source content, so edits
and model changes invalidate affected vectors. Writes are atomic; corrupt cache
entries are regenerated. Vectors with invalid values, zero norm or mismatched
dimensions are rejected. Delete the ignored cache directory to force a rebuild.
There is no vector database and no query embedding persistence.

`app/investigator.py` exposes three model-callable tools: `get_job_metadata`,
`search_job_logs` (both reuse `app/tools.py`) and `search_runbooks_semantic`.
The tool closures bind the investigation's job ID so the model cannot read another
job by supplying its ID. Semantic retrieval is distinct from the unchanged exact
`app.tools.get_matching_runbooks` function.

The loop allows **at most six total tool calls and seven chat requests**, with
parallel calls rejected. Invalid tool arguments consume budget;
there is no unbounded retry/correction loop. All three retrieval tools must
succeed before a final answer can be accepted. Until they do, the next required
source is the only offered tool and OpenRouter tool choice is required, enforcing
serial metadata → logs → semantic retrieval before allowing a final answer. Agent log searches are capped at
10 hits and two surrounding events per side; semantic searches at three sections.
Each tool response is capped at 20,000 characters, and each chat response at 2,000
completion tokens. Oversized results produce a safe tool error and never enter
the model context. The existing JSON log column is still loaded/scanned locally.
Request timeouts are shortened to the remaining overall budget, and the deadline
is checked between operations. This is not process-level cancellation of local
CPU/database operations.

Pydantic validates the strict output schema. Citations must match the tool evidence
ledger; stored metadata/logs and catalog text are checked again before persistence.
A PostgreSQL row lock serializes findings appends at save time and protects job
snapshot validation through commit. SQLite has different concurrency semantics;
these tests establish functional parity, not multi-writer concurrency guarantees.
A non-ESCALATE proposal must name a retrieved runbook version and an exact action
matching the job's persisted error code; it also requires a failed job. Preconditions
are **not** evaluated or authorized by this agent. Any proposed action still needs
an independent evidence/authorization gate before a future executor can use it.
Semantic similarity alone can never satisfy that gate.

Source text is treated as untrusted data in the system prompt. Citation checks
prove source existence and snapshot consistency, not that the model's reasoning
is correct or that evidence logically supports every sentence. Human review is
required. Unknown queries may yield no semantic matches; the model must propose
ESCALATE rather than invent a runbook. Refusals, truncation, provider failures,
invalid citations, changed evidence and budget exhaustion fail without saving
partial findings. Provider exception text is suppressed in CLI output.

### Tests and current verification

```bash
uv run python -m pytest -q
# Use a dedicated PostgreSQL test DB and TEST_DATABASE_URL as described above:
uv run python -m pytest -q --postgres
```

Ordinary tests inject deterministic semantic vectors and scripted model messages;
an HTTP mock also exercises the real SDK request/response serialization. Tests
cover paraphrased retrieval, no matches, source/version fidelity, cache reuse and
invalidation, invalid vectors, bounded tool calls, malformed/cross-job arguments,
wrong or stale evidence, exact-policy proposal checks, failures, timeouts, and CLI
persistence without recovery side effects. Fake semantic vectors test wiring and
ranking mechanics; they do not measure real embedding relevance or model accuracy.

Real local embedding smoke tests are opt-in, so ordinary tests never download a
model. After warming the weights, run these completely offline:

```bash
RUN_LOCAL_EMBEDDING_TESTS=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 uv run python -m pytest -q
```

They verify real semantic paraphrases for abandoned workspace locks, malformed
input and unexplained crashes, plus an unrelated astronomy query with no matches.
A vague query about a vanished worker can rank the lock policy above the unknown-
failure policy; semantic scores are relevance hints and exact-policy/evidence
checks still govern proposals. The threshold is not a calibrated safety decision.

Verification on December 4, 2026: **122 passed on SQLite and 122 passed on
PostgreSQL 16**, with real offline MiniLM tests enabled. This retains the 114
regression cases (provider-specific expectations updated for OpenRouter/local
embeddings) and adds eight checks. Ordinary offline mocked runs pass 118 tests
and skip the four opt-in real-embedding cases.

A fresh-process live CLI run on the existing pending synthetic scenario A
succeeded and appended one preliminary finding. It made three successful calls:
metadata, log search and semantic retrieval. Actual runbook hits were
`stale-workspace-lock@1:overview` (cosine 0.7221) and
`stale-workspace-lock@1:action-0` (0.5917). All six citations matched retrieved
metadata or runbook sources. The literal log query returned no entries; the result
explicitly reported this gap and the unavailable prior recovery-attempt count.
The conditional proposed action was `cleanup_workspace_and_retry`, with
`execution_authorized=false`; no recovery ran. Job data, recovery records,
investigation lifecycle and final report remained unchanged.

The successful run reported 4,772 prompt tokens, 531 completion tokens, zero remote
embedding tokens and $0 provider cost. Earlier compatibility attempts were rejected
for skipped evidence tools or batched calls and saved no findings. Required serial
tool offering resolved those failures without increasing the six-call limit.
Credentials were loaded from the ignored local environment and never logged.

## Task 3: explicit deterministic recovery simulation

Task 2 investigation remains read-only. After saving preliminary findings for an
existing investigation, explicitly request authorization and simulated initiation:

```sh
curl -X POST http://127.0.0.1:8000/investigations/INVESTIGATION_UUID/recovery
```

The new endpoint takes no body. It returns `authorization` with `decision`
(`AUTHORIZED` or `REJECTED`), `reason` and `evidence`, plus `attempt_id`,
`initiated` and `repeated`. A policy rejection returns HTTP 200 with `REJECTED`;
a missing investigation returns 404. Existing endpoint meanings are unchanged.
No LLM tool can call the executor, and investigation completion never starts recovery.

The validator loads the exact proposed runbook ID/version and permitted action,
compares saved metadata and cited evidence with current database state, and evaluates
each equality precondition with strict value types. It independently reads structured
job logs to establish input validation, stale lock ownership, zero active workers and
the matching failure episode. Missing, duplicate, contradictory, malformed or stale
evidence rejects authorization. Freshness means an unchanged saved job snapshot
and an unambiguous ordered failure episode; fixture dates are historical, so no
wall-clock age inference is made. An empty model log search can pass only when this
independent database retrieval establishes all required log facts. The attempt count
comes from all recovery attempts across every investigation of the job. Model prose,
claims about prior attempts, semantic similarity and fixture expected outcomes never
authorize execution.

Only `cleanup_workspace_and_retry` is implemented. No existing runbook permits
cancellation. The simulation records workspace cleanup and one initiated retry in
the existing recovery-attempt table and appends a job log. It makes no filesystem
changes or scheduler calls. The job becomes `pending`; the attempt remains `pending`,
with no completion timestamp or verification results. Investigation status and final
report remain unchanged. This records initiation, **not successful recovery**.

The recovery service requires a fresh dedicated SQLAlchemy session and owns its
transaction. PostgreSQL locks the investigation and job rows before validation;
SQLite takes a write reservation with `BEGIN IMMEDIATE` before reading. The job
lock serializes requests even across separate investigations. Authorization,
attempt insertion, audit findings and simulated state changes commit atomically.
An insertion failure rolls everything back. The investigation UUID is the stable
request identity: repeating it returns its original attempt without another action.
Another investigation for that job cannot bypass the one-attempt limit. These
invariants apply to the application service; direct administrative SQL writes must
respect the same locking protocol. No schema migration is required.

Read authorization evidence and pending attempts through the existing
`GET /investigations/{id}` endpoint. Rejections are preserved in investigation
findings and leave the job unchanged. Approved attempts preserve the complete
runbook, job snapshot, independently verified log proof, attempt count and simulated
step history for subsequent verification.

Task 3 stops at initiation. Task 4 below adds explicit outcome verification,
bounded reinvestigation and final reporting. Background work and polling remain
outside the implementation.

Tests use the existing SQLite/PostgreSQL test harness. Concurrency tests use
independent connections (a file-backed database on SQLite), covering both repeated
requests and separate investigations for the same job. Enable the cached MiniLM
integration checks with `RUN_LOCAL_EMBEDDING_TESTS=1 HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1` when running either suite.

## Task 4: simulated outcomes, bounded reinvestigation and final reports

After explicit recovery initiation, the job and attempt remain pending. Advance
and inspect the **local simulator** through the application service:

```sh
# Report a still-running simulated retry; this never marks it failed.
curl -X POST http://127.0.0.1:8000/investigations/INVESTIGATION_UUID/outcome \
  -H 'Content-Type: application/json' \
  -d '{"attempt_id":"ATTEMPT_UUID","phase":"running"}'

# Explicitly advance the local simulator to its versioned completion result.
curl -X POST http://127.0.0.1:8000/investigations/INVESTIGATION_UUID/outcome \
  -H 'Content-Type: application/json' \
  -d '{"attempt_id":"ATTEMPT_UUID","phase":"completed"}'
```

This is an explicit simulation command, not an external callback receiver. Clients
cannot supply status, exit codes, record counts, checksums or a success assertion;
extra request fields are rejected. A future worker can call `process_outcome` with
the same fresh-session contract. No polling worker or real scheduler is present.

The server reads versioned scheduler result fixtures in `app/data/retry_results/`.
Scenario A completes successfully with matching input/output record counts and
checksums; B completes with a nonzero exit code and `STORAGE_UNAVAILABLE`.
The simulator is separate from the LLM and does not use incident
`expected_resolution` values. Unknown jobs or modified original fixture snapshots
have no inferred scheduler outcome. Supporting more jobs requires authoritative
simulator fixtures or a future scheduler adapter.

Verification checks source identity/version/content digest, attempt and job binding,
observation timestamps, unchanged database job evidence, scheduler completion and
exit code. Successful completion also requires matching record counts and checksum
values with an explicit valid-checksum assertion. A running result stays pending;
a completed scheduler run with failed output verification is a failed recovery.
Invalid, contradictory or stale evidence returns HTTP 409 and rolls back all changes;
a missing investigation/attempt returns 404. Repeated observations are idempotent.
Running observations after completion and changed source fixtures are rejected.

`GET /investigations/{id}` now includes `recovery_state`:

- `AWAITING_RETRY_RESULT`: initiated or running; no final report yet.
- `RECOVERED`: independently verified success; job and attempt succeeded.
- `RECOVERY_FAILED`: verified terminal failure with reinvestigation pending/in progress.
- `ESCALATED`: authorization rejected, or failed recovery reported after reinvestigation.

These values are persisted as lifecycle findings and exposed through a property.
Existing database status enums, tables and constraints are unchanged. Original Task 3
pending attempts expose `AWAITING_RETRY_RESULT` without a migration or reseeding.
Existing rejection records acquire a final report when recovery is explicitly
requested again; historical reports are not rewritten at startup.

On terminal failure, the service atomically records failed job/attempt state,
verification evidence, new synthetic logs and a durable reinvestigation claim.
It then calls the existing Nemotron/OpenRouter investigator with local MiniLM,
outside database write locks. Context includes original findings, authorization,
failed action, verified result, new logs and the exhausted automated retry budget.
One investigator invocation is allowed, using its existing bounded tool protocol.
The agent remains read-only; any retry suggestion is supplementary text and cannot
cause execution. Configuration/provider/validation failures produce a sanitized,
deterministic fallback escalation. Duplicate processing never invokes it again.
Concurrent duplicates may observe `RECOVERY_FAILED` until the original caller
finishes; subsequent reads expose the final escalation report.

If a process dies after claiming reinvestigation, at-most-once invocation deliberately
takes precedence over automatically retrying the provider. Finish reporting explicitly:

```sh
curl -X POST http://127.0.0.1:8000/investigations/INVESTIGATION_UUID/recovery/ATTEMPT_UUID/finalize
```

This endpoint requires a verified failed attempt, creates a deterministic fallback
escalation, and never calls the model. Repeated finalization is idempotent. Calling it
while an agent is still in progress chooses fallback reporting; the eventual agent
response cannot overwrite the already persisted final report.

Final reports include identifiers, initial diagnosis, original failure, proposed action,
exact runbook reference, authorization and reason, recovery history, completion and
verification evidence, optional reinvestigation findings, final status and next steps.
Authorization rejection now closes the investigation as escalated, writes a report,
and changes neither the job nor executed-attempt history. The same rejection request
returns the persisted decision. All Task 3 job-wide retry-limit checks remain intact.

Validation distinguishes deterministic simulation from model behavior: the outcome
fixtures and database transitions run end to end; reinvestigation tests use scripted
or failing providers, including the existing investigator's actual tool loop.
Cached real MiniLM inference checks remain enabled in the full-suite verification.
No live OpenRouter/Nemotron call was made as part of Task 4 verification.
