# RecoverFlow AI

A local portfolio backend for evidence-backed investigation and **simulated** recovery
of failed batch jobs. It combines FastAPI, PostgreSQL, a bounded OpenRouter/Nemotron
agent, Python evidence tools, local MiniLM retrieval, deterministic policy checks,
an independent Python worker, outcome verification and final reporting.

The default demonstrations use an explicitly labelled scripted provider and toy
embeddings. They need no API key or model download. Live OpenRouter and real local
MiniLM are optional. Neither LLM output nor semantic similarity authorizes recovery.
No real scheduler, filesystem cleanup, proprietary data or destructive action is used.

## Architecture

```mermaid
flowchart TD
    User[API client / demonstration command] --> API[FastAPI]
    API <--> DB[(PostgreSQL: jobs, investigations, attempts)]
    User --> CLI[Explicit investigation CLI]
    CLI --> Agent[Bounded read-only investigator]
    Agent <--> Provider[OpenRouter / Nemotron OR explicit mock]
    Agent --> Tools[Job metadata and literal log search]
    Tools --> DB
    Agent --> RAG[Semantic runbook retrieval]
    RAG --> Encoder[Local MiniLM OR labelled demo toy vectors]
    RAG --> Books[Versioned JSON runbooks]
    Agent --> DB
    API --> Policy[Deterministic policy validator]
    Policy --> Books
    Policy --> DB
    Policy --> Executor[Atomic simulated cleanup and retry initiation]
    Executor --> DB
    Worker[Separate Python polling worker] --> DB
    Worker --> Simulator[Persisted availability + versioned scheduler result fixtures]
    Worker --> Verify[Outcome verification]
    Simulator --> Verify
    Verify --> DB
    Verify -->|Verified failure, at most once| Agent
    Verify --> Report[Deterministic final report / escalation]
    Report --> DB
```

1. The API creates a pending investigation for a failed job.
2. An explicit CLI investigation runs up to six read-only tool calls: database
   metadata, literal log search and semantic runbook retrieval. Structured output
   and source references are checked before saving preliminary findings.
3. A separate recovery request loads the exact runbook ID/version and permitted
   action, checks strictly typed preconditions, independently reads structured logs,
   and counts all attempts for the job. Gaps, contradictions or stale evidence reject
   authorization and produce escalation without changing the job.
4. Authorization, audit evidence, attempt insertion and simulated initiation commit
   atomically. The API returns while job and attempt are pending.
5. The worker polls committed attempts independently. Availability time only releases
   a fixture result; verification checks identity, chronology, scheduler completion,
   exit code, record counts and checksums. A running job stays pending.
6. Verified success marks the job/attempt succeeded and investigation recovered.
   Verified failure commits its evidence and a durable reinvestigation claim before
   one read-only agent invocation. The final outcome is escalation, even if the agent
   suggests another retry. Provider/configuration failures produce deterministic fallback.
7. GET endpoints expose the persisted evidence, lifecycle state and final report.

## Requirements and configuration

Use Docker with Compose for the complete local stack, or Python 3.11+ plus an existing
PostgreSQL server for native development. Dependencies are locked in `uv.lock`.
Linux uses CPU-only PyTorch; the MiniLM model and CPU inference implementation are unchanged.

```sh
cp .env.example .env  # Only if you do not already have a configured .env.
```

Set your own `POSTGRES_PASSWORD` and the matching URL-encoded password in
`DATABASE_URL`. Keep `.env` local; it is Git-ignored and excluded from the Docker
build context. Existing configured `.env` files need not be replaced. Compose uses
the same URL credentials and overrides only database host/port inside containers.
There is no embedded fallback database or application password.

| Variable | Default / requirement |
| --- | --- |
| `DATABASE_URL` | Required `postgresql+psycopg://user:URL_ENCODED_PASSWORD@localhost:5432/database` |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Required by Compose; match `DATABASE_URL` |
| `POSTGRES_PORT` / `API_PORT` | Host ports `5432` / `8000` |
| `DATABASE_HOST`, `DATABASE_PORT` | Optional address overrides; Compose supplies `postgres`, `5432` |
| `APP_NAME` | `RecoverFlow AI` |
| `REINVESTIGATION_MODE` | `mock`; set `live` explicitly to use OpenRouter after verified failure |
| `OPENROUTER_API_KEY` | Required only for live investigation/reinvestigation; never logged |
| `LLM_MODEL` | `nvidia/nemotron-3.5-super-vl:free` |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` |
| `EMBEDDING_MODEL_CACHE_DIR` | `.cache/sentence-transformers` |
| `EMBEDDING_LOCAL_FILES_ONLY` | `false`; set `true` after caching the live model |
| `EMBEDDING_CACHE_DIR` / `RAG_MIN_SIMILARITY` | `.cache/runbook-embeddings` / `0.3` |
| `LLM_TIMEOUT_SECONDS` / `INVESTIGATION_TIMEOUT_SECONDS` | `30` / `180` |
| `WORKER_POLL_SECONDS` / `WORKER_BATCH_SIZE` | `2` / `50` |
| `WORKER_MAX_ERRORS` | `3` consecutive transient errors |
| `WORKER_RETRY_SECONDS` / `WORKER_MAX_BACKOFF_SECONDS` | `2` / `60` |
| `WORKER_REINVESTIGATION_GRACE_SECONDS` | `900` before interrupted claims receive fallback reporting |
| `SIMULATOR_AUTO_COMPLETE` | `true`; captured per attempt at initiation |
| `SIMULATOR_COMPLETION_DELAY_SECONDS` | `2`; readiness delay, never an outcome decision |
| `TEST_DATABASE_URL` | Dedicated PostgreSQL test database, used only with `--postgres` |

Keep OpenRouter requests optional. API startup, seeding, mock demonstrations and
mock-mode worker operation do not call OpenRouter or load/download MiniLM weights.
The live transport has zero SDK retries and a zero-price provider filter; unavailable
models/providers fail safely rather than switching to a paid endpoint.

## Start with Docker Compose

```sh
docker compose --profile app up --build -d --wait
docker compose --profile app ps
curl http://127.0.0.1:8000/health
```

The optional `app` profile starts PostgreSQL, a one-shot `init` service, FastAPI and
the independent worker. `init` runs `bootstrap`: create missing tables, seed original
incidents and add the running-demo fixture. Inserts are idempotent and preserve all
existing job modifications, attempts and reports. API and worker wait for initialization;
the API has an HTTP health check. There is no implicit seed on an API request.

`docker compose up -d --wait postgres` still supports the original native development
workflow. The Docker image uses the lockfile, excludes local secrets/caches, and runs
as a non-root user. A named cache volume supports optional live model downloads.
The first build requires network access for images and Python packages, even for mock demos.

```sh
docker compose --profile app logs --tail=100 api worker
docker compose --profile app stop
```

`stop` preserves data. Do not use `down -v` against a database whose evidence you want
to keep. PostgreSQL initialization credentials apply only when creating a new volume;
editing `.env` does not change the password in an existing PostgreSQL cluster.

## The four complete demonstrations

These are **offline mock investigations with real backend policy, database, worker,
simulation, verification and reporting**. They are not real LLM or MiniLM inference.
Keep `REINVESTIGATION_MODE=mock` for the reproducible offline demonstration.

| Demo | Job UUID suffix | Result |
| --- | --- | --- |
| A | `000000000001` | Investigation → authorized retry → verified success → `RECOVERED` |
| B | `000000000002` | Investigation → authorized retry → verified failure → one reinvestigation → `ESCALATED` |
| C | `000000000003` | Invalid-input runbook permits no recovery → safe rejection → `ESCALATED`; no attempt |
| D | `000000000005` | Investigation → authorized retry → still running → `AWAITING_RETRY_RESULT` retained |

Full job UUIDs start with `00000000-0000-4000-8000-`. The original unknown-failure
fixture `...0004` is preserved; the final demo D uses a separate `...0005` fixture so
all four demonstrations can run together without resetting a job or granting another retry.

```sh
docker compose --profile app exec api python -m app.demo A
docker compose --profile app exec api python -m app.demo B
docker compose --profile app exec api python -m app.demo C
docker compose --profile app exec api python -m app.demo D
```

Each command creates or reuses that job's investigation, runs the real investigator
tool loop with a scripted provider if needed, and requests recovery through HTTP.
It prints the investigation ID and current state, then returns without waiting for
the retry. Repeating the command reads the existing case and never resets data or
requests a second attempt. After the worker has polled, repeat A/B to see final states;
D remains pending across polls and worker restarts. Inspect the complete report using:

```sh
curl http://127.0.0.1:8000/investigations/INVESTIGATION_UUID
```

Already-used jobs retain their existing reports and one-retry limit. For a completely
fresh demonstration, use a separately configured empty database/Compose project;
seeding deliberately does not reset your original database. A live pre-existing case
may reject authorization if its saved evidence is incomplete or stale.

For a step-by-step demonstration instead of the convenience command:

```sh
curl -X POST http://127.0.0.1:8000/investigations \
  -H 'Content-Type: application/json' \
  -d '{"job_id":"00000000-0000-4000-8000-000000000001"}'
# Copy the returned investigation id:
docker compose --profile app exec api python -m app.cli investigate INVESTIGATION_UUID --mock
curl -X POST http://127.0.0.1:8000/investigations/INVESTIGATION_UUID/recovery
curl http://127.0.0.1:8000/investigations/INVESTIGATION_UUID
```

Initial investigation remains an explicit CLI operation; it never runs recovery.
Closed cases and jobs with existing attempts reject a new initial diagnosis. For
**live** investigation, configure your OpenRouter key and omit `--mock`. That path
uses the unchanged Nemotron transport and real local MiniLM. Set
`REINVESTIGATION_MODE=live` before starting/recreating the worker if its failure analysis
should also use the live provider. Real provider output can safely reject/escalate a
case rather than produce the scripted expected result.

## Native development

```sh
uv sync --locked --extra dev
# Or: python3.11 -m venv .venv; .venv/bin/python -m pip install -e '.[dev]'
docker compose up -d --wait postgres
.venv/bin/python -m app.cli bootstrap
# Terminal 1:
.venv/bin/python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
# Terminal 2:
.venv/bin/python -m app.worker
# Terminal 3:
.venv/bin/python -m app.demo A
```

If pip is used on Linux, install CPU PyTorch first from its official CPU index to
avoid unnecessary CUDA packages. `uv` selects CPU wheels automatically from the lock.
The original `init-db`, `seed`, and live `investigate` commands remain available;
`seed` still inserts only the original four incident fixtures. `bootstrap` additionally
inserts the dedicated running demonstration. `init-db` uses `create_all`, not a migration
engine; no schema changes were needed for the final engineering pass.

## API and lifecycle contract

| Endpoint | Meaning |
| --- | --- |
| `GET /health` | Database connectivity: `200` healthy, `503` unavailable; not a schema check |
| `GET /jobs/{id}` | Job status, structured failure details and logs |
| `POST /investigations` | Body `{"job_id":"UUID"}`; `201`, requires a failed job |
| `GET /investigations/{id}` | Status, `recovery_state`, findings, final report and attempt history |
| `POST /investigations/{id}/recovery` | No body; explicit authorization and simulated initiation |
| `POST /investigations/{id}/outcome` | Debug command: `{"attempt_id":"UUID","phase":"running"}` or `"completed"` |
| `POST /investigations/{id}/recovery/{attempt_id}/finalize` | Deterministic fallback report for an interrupted verified failure |

Unknown IDs return `404`; invalid requests return `422` without echoing arbitrary
sensitive input. State/evidence conflicts return `409`. Policy rejection deliberately
returns `200` with `authorization.decision=REJECTED`, reason and evidence. Database
outages/runtime configuration errors return sanitized `503` responses. No credentials,
request bodies, raw provider exceptions or connection strings are included in application logs.
Application events use JSON with event names, status, timing and relevant identifiers.

Job status is `pending`, `running`, `succeeded`, or `failed`; recovery attempt outcome
is `pending`, `succeeded`, or `failed`. Investigation status preserves the existing
`pending`, `investigating`, `recovered`, `escalated` database values. The richer persisted
lifecycle is exposed as `recovery_state`:

- `AWAITING_RETRY_RESULT`: initiated or running; no final report.
- `RECOVERED`: independently verified scheduler and output success.
- `RECOVERY_FAILED`: verified terminal failure, before reinvestigation/fallback finishes.
- `ESCALATED`: policy rejection, or final report after failed recovery.

Final reports include identifiers, original failure, initial diagnosis, proposed action,
exact runbook version, authorization reason/evidence, attempt history, completion and
verification evidence, optional reinvestigation findings, final outcome and next steps.
The manual outcome endpoint is synchronous and can invoke reinvestigation; normal
asynchronous operation uses `/recovery` and the worker. It can explicitly complete
the held-running demo using its authoritative completion fixture, for debugging.

## Safety, concurrency and restarts

- Only `cleanup_workspace_and_retry` is supported; no runbook authorizes cancellation.
  Nothing touches a real filesystem workspace or scheduler.
- Authorization re-reads authoritative job state, validates exact runbook membership,
  evaluates strict equality preconditions and verifies structured log facts independently
  of model search results. Unverified attempt counts never default to zero.
- Freshness is an unchanged database snapshot and an unambiguous failure episode.
  Historical synthetic log dates are intentional; no wall-clock log-age inference is used.
- Investigation/job row locks serialize authorization with attempt creation. Every
  investigation of a job shares the same maximum of one automated retry, including
  failed attempts. Repeated requests return the original attempt.
- Workers use nonblocking session advisory locks across their entire processing call;
  service write transactions remain short. SQLite tests use same-host OS file locks.
  Process/connection loss releases the worker guard; transactional evidence and claims persist.
- One replaceable `worker_control` finding stores due time, consecutive errors and a
  halted flag. Operational database errors have bounded exponential backoff. Invalid
  evidence or exhausted retries halts that attempt without fabricating a job outcome.
  Whole-database outages have a bounded cycle budget, then worker exit code `1`.
- A failed recovery commits its durable invocation claim before provider work. No duplicate
  callback, competing worker or restart invokes that model a second time. After the grace
  period, interrupted claims use the existing deterministic fallback finalizer.
- A healthy worker holds its advisory guard during reinvestigation. Manual requests do
  not hold that guard; keep the grace period longer than expected manual model-load/provider
  time. An expired manual claim may receive a fallback report; a late response cannot
  overwrite an already persisted report. Finalization rechecks verified job evidence.
- SIGINT/SIGTERM interrupt idle polling promptly. Active verification/provider work finishes
  before exit. Compose allows 210 seconds for normal worker shutdown; cold model loading
  can take longer, so warm/cache live models. Hard exits are safe but can require fallback.
- Legacy attempts without an availability schedule conservatively remain running until a
  manual outcome command. Existing reports and original fixture IDs remain compatible.

Halted attempts are visible in findings and sanitized logs. After resolving the cause,
use the debugging endpoints; deliberate retry-control resets require trusted database
administration. There is no public reset route or automatic second recovery attempt.

## Tests and CI

```sh
# Fast, network-free tests; four optional real-MiniLM checks are skipped:
uv run --locked --extra dev python -m pytest -q

# PostgreSQL: create a dedicated test database and set TEST_DATABASE_URL privately.
# It must use postgresql+psycopg:// and a role allowed to create schemas.
uv run --locked --extra dev python -m pytest -q --postgres

# After real MiniLM weights are cached, include actual local inference checks:
RUN_LOCAL_EMBEDDING_TESTS=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  .venv/bin/python -m pytest -q
RUN_LOCAL_EMBEDDING_TESTS=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  .venv/bin/python -m pytest -q --postgres
```

`--postgres` requires an available dedicated `TEST_DATABASE_URL`; it never silently
substitutes SQLite. Every test creates and drops only its unique schema. Tests use
scripted/mocked LLMs, genuine policy and transaction services, deterministic simulated
outcomes, independent processes, concurrent requests/workers, SIGTERM and hard process
exit. The complete four-demonstration integration test uses the same API and commands'
application functions as the manual workflow. No automated test calls OpenRouter.

GitHub Actions runs SQLite and PostgreSQL suites with a disposable PostgreSQL service,
locked CPU dependencies and no API secrets. Its database password is an intentionally
public, short-lived CI-only value; it is not a local/application credential. Optional
real-MiniLM model-download tests are skipped in CI; local cached-inference checks can
be enabled as above. Remote CI execution requires committing/pushing and is not implied
by local verification.

## Project structure

```text
.github/workflows/tests.yml    SQLite + PostgreSQL CI
.dockerignore                 Exclude local credentials and caches from builds
.env.example                  Complete local configuration template
.gitignore
.python-version
Dockerfile                    Locked non-root application image
compose.yaml                  PostgreSQL plus optional init/API/worker profile
pyproject.toml                 Dependencies and CPU-only Linux torch source
uv.lock                       Locked dependency graph
README.md
app/
  __init__.py
  catalog.py                  Typed, versioned fixture/runbook loading and insert-only seeding
  cli.py                      init-db, seed, bootstrap, investigate [--mock]
  config.py                   Validated database, worker, simulator and agent settings
  database.py                 SQLAlchemy engine/session boundary
  demo.py                     Offline API + investigator orchestration, A/B/C/D
  embeddings.py               Real local MiniLM encoder
  investigator.py             Bounded, source-checked read-only tool loop
  llm.py                      Live OpenRouter transport
  logging_config.py           Structured, sanitized application events
  main.py                     FastAPI routes and error handling
  mock_agent.py               Explicit scripted provider and toy demo embeddings
  models.py                   Three existing database tables and lifecycle view
  outcomes.py                 Verification, durable claim and failure finalization
  policy.py                   Deterministic authorization
  rag.py                      Source-preserving semantic retrieval and cache
  recovery.py                 Atomic simulated initiation
  reinvestigation.py          Mock/live existing-agent adapter
  reporting.py                Deterministic evidence-backed reports
  schemas.py                  API response/request models
  simulator.py                Scheduler evidence verification and availability
  tools.py                    Deterministic read-only evidence tools
  worker.py                   Separate database polling process
  data/
    incidents/
      a_retry_succeeds.json
      b_retry_fails.json
      c_recovery_prohibited.json
      d_unknown_issue.json
    demos/running.json        Dedicated held-running demonstration
    retry_results/
      a.json
      b.json
      running.json
    runbooks/
      stale_workspace_lock.json
      invalid_input.json
      unknown_failure.json
tests/
  conftest.py
  test_api.py
  test_catalog_and_database.py
  test_embeddings.py
  test_investigator.py
  test_llm_and_cli.py
  test_local_semantic_integration.py
  test_mvp_integration.py
  test_outcomes.py
  test_rag.py
  test_recovery.py
  test_tools.py
  test_worker.py
```

Ignored `.env`, `.venv`, `.cache`, pytest caches, IDE files and generated egg-info
are local runtime artifacts. They are not source files or required to be committed.
No Git history rewrite or destructive cleanup is part of project setup.

## Design decisions and limitations

This is a portfolio MVP, not a production deployment. The scheduler/output facts are
synthetic fixtures; matching fixture checksums do not prove real external output integrity.
The offline mode demonstrates wiring and safety, not model quality. Live OpenRouter
availability, structured-output compatibility and free-model capacity can vary; the
application rejects unsupported output instead of weakening safety or changing providers.

There is no authentication, frontend, cloud service, real cleanup, real scheduler,
LangGraph, Redis, Celery, Kafka or Kubernetes. Keep the API bound to localhost; Docker
publishes its port on loopback. Workers are sequential and use an extra PostgreSQL
connection for advisory locking. Candidate discovery scans eligible history and filters
due state in Python. JSON logs/evidence and reports are bounded by this small synthetic
catalog rather than designed for production log volume.

Future scaling work would normalize/index queue state, add migrations and a trusted
scheduler adapter, externalize immutable logs/output evidence, introduce access control,
add supervision/metrics and tune connection budgets. These are deliberately outside
this final local engineering pass. Run a separate demo database if you need fresh
results; never bypass the one-retry rule by resetting evidence in place.


## Final local verification

The final engineering pass passed **244 tests on SQLite and 244 on PostgreSQL**,
including actual cached MiniLM inference checks. A separate, disposable Compose stack
was built and started with initialization, API and worker services. Its A/B/C/D demo
commands reached `RECOVERED`, `ESCALATED`, `ESCALATED`, and
`AWAITING_RETRY_RESULT`, respectively. Repeated demo commands and a worker restart
preserved the same investigations and outcomes. That temporary stack and its volumes
were removed; the existing development database was not reset or used for the smoke test.

The container smoke test used the labelled mock provider/toy embeddings. No live
OpenRouter call was made during this pass. The source audit found no local API key,
password or database URL in tracked/proposed files. GitHub Actions configuration was
validated locally; remote CI has not run because these changes have not been pushed.
