from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import signal
import subprocess
import sys
from threading import Barrier, Event
from time import monotonic

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.catalog import load_incidents, seed_incidents
from app.config import SimulatorSettings, WorkerSettings
from app.database import Base
from app.models import Investigation, Job, RecoveryAttempt, RecoveryState
from app.outcomes import OutcomeRequest, process_outcome
from app.simulator import OutcomeConflict, available_phase
from app.worker import Worker, attempt_guard
from test_outcomes import setup_retry, unavailable, scripted_reinvestigator
from test_recovery import save_proposal


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def config(**changes):
    return WorkerSettings(_env_file=None, **changes)


@contextmanager
def independent_database(engine, tmp_path):
    if engine.dialect.name == "sqlite":
        database = create_engine(f"sqlite:///{tmp_path / 'worker.db'}", connect_args={"timeout": 10})
        Base.metadata.create_all(database)
    else:
        database = engine
    try:
        yield database
    finally:
        if database is not engine:
            database.dispose()


def saved(engine, identity, attempt_id):
    with Session(engine) as session:
        investigation = session.get(Investigation, identity)
        attempt = session.get(RecoveryAttempt, attempt_id)
        job = session.get(Job, investigation.job_id)
        return {"state": investigation.recovery_state, "report": investigation.final_report,
                "findings": investigation.findings, "outcome": attempt.outcome,
                "completed_at": attempt.completed_at, "logs": job.logs, "status": job.status,
                "verification": attempt.verification_results,
                "count": session.scalar(select(func.count()).select_from(RecoveryAttempt))}


def test_api_returns_pending_then_worker_verifies_success(client, engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "3600")
    with Session(engine) as session:
        identity = save_proposal(session)
    before = monotonic()
    result = client.post(f"/investigations/{identity}/recovery").json()
    assert monotonic() - before < 3
    attempt_id = result["attempt_id"]
    assert result["initiated"]
    initial = client.get(f"/investigations/{identity}").json()
    assert initial["recovery_state"] == "AWAITING_RETRY_RESULT" and initial["final_report"] is None
    assert initial["recovery_attempts"][0]["verification_results"] is None
    clock = Clock()
    worker = Worker(engine, config(), clock=clock, investigator=unavailable)
    assert worker.run_once()["processed"] == 1
    assert client.get(f"/jobs/{load_incidents()[0].job.id}").json()["status"] == "running"
    clock.advance(3601)
    assert worker.run_once()["processed"] == 1
    final = client.get(f"/investigations/{identity}").json()
    assert final["recovery_state"] == "RECOVERED"
    assert final["final_report"]["verified_outcome"]["passed"] is True
    assert worker.run_once()["processed"] == 0


def test_worker_failure_reinvestigates_once_and_escalates(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine, 1)
    captured = []
    worker = Worker(engine, config(), investigator=scripted_reinvestigator(tmp_path, captured))
    assert worker.run_once()["processed"] == 1
    result = saved(engine, identity, attempt_id)
    assert result["state"] == RecoveryState.ESCALATED and result["outcome"] == "failed"
    assert result["report"]["reinvestigation"]["status"] == "COMPLETED"
    assert captured[0]["automated_retry_budget_remaining"] == 0
    assert worker.run_once()["processed"] == 0 and len(captured) == 1
    assert result["count"] == 1


def test_provider_failure_worker_fallback_is_sanitized(engine, monkeypatch, caplog):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine, 1)
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        return unavailable()

    worker = Worker(engine, config(), investigator=fail)
    assert worker.run_once()["processed"] == 1
    result = saved(engine, identity, attempt_id)
    assert result["report"]["reinvestigation"]["status"] == "FALLBACK"
    assert "secret" not in json.dumps(result["report"]) + caplog.text
    worker.run_once()
    assert calls == [1]


def test_indefinitely_running_across_polls_and_worker_restart(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_AUTO_COMPLETE", "false")
    identity, attempt_id = setup_retry(engine)
    clock = Clock()
    for _ in range(6):
        worker = Worker(engine, config(), clock=clock, investigator=unavailable)
        assert worker.run_once()["processed"] == 1
        result = saved(engine, identity, attempt_id)
        assert result["state"] == RecoveryState.AWAITING_RETRY_RESULT
        assert result["status"] == "running" and result["outcome"] == "pending"
        assert result["completed_at"] is None and result["report"] is None
        clock.advance(86400)
    assert len(result["logs"]) == 5  # Repeated running observations do not grow logs.
    # Manual debugging endpoint/service can still explicitly complete the simulator.
    with Session(engine) as session:
        assert process_outcome(identity, OutcomeRequest(attempt_id=attempt_id, phase="completed"),
                               session=session, investigator=unavailable).state == RecoveryState.RECOVERED


def test_restart_uses_original_availability_not_new_environment(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "100")
    identity, attempt_id = setup_retry(engine)
    clock = Clock()
    assert Worker(engine, config(), clock=clock).run_once()["processed"] == 1
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    clock.advance(3)
    assert Worker(engine, config(), clock=clock).run_once()["processed"] == 1
    assert saved(engine, identity, attempt_id)["outcome"] == "pending"
    clock.advance(100)
    assert Worker(engine, config(), clock=clock).run_once()["processed"] == 1
    assert saved(engine, identity, attempt_id)["state"] == RecoveryState.RECOVERED


@pytest.mark.parametrize("scenario", [0, 1])
def test_duplicate_workers_one_result_and_at_most_one_reinvestigation(engine, tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    with independent_database(engine, tmp_path) as database:
        identity, attempt_id = setup_retry(database, scenario)
        barrier = Barrier(2)
        calls = []

        def provider(*args, **kwargs):
            calls.append(1)
            return unavailable()

        def run(_):
            barrier.wait(timeout=10)
            return Worker(database, config(), investigator=provider).run_once()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, [0, 1]))
        assert sum(result["processed"] for result in results) == 1
        result = saved(database, identity, attempt_id)
        assert result["count"] == 1 and len(calls) == scenario
        assert result["state"] == (RecoveryState.RECOVERED if scenario == 0 else RecoveryState.ESCALATED)
        assert len([entry for entry in result["logs"] if entry["event"] in {"retry_succeeded", "retry_failed"}]) == 1


def test_guard_held_across_provider_call_without_write_transaction(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    with independent_database(engine, tmp_path) as database:
        identity, attempt_id = setup_retry(database, 1)
        entered, release = Event(), Event()
        calls = []

        def provider(*args, **kwargs):
            calls.append(1)
            entered.set()
            assert release.wait(timeout=15)
            return unavailable()

        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(Worker(database, config(), investigator=provider).run_once)
            try:
                assert entered.wait(timeout=15)
                assert saved(database, identity, attempt_id)["state"] == RecoveryState.RECOVERY_FAILED
                duplicate = Worker(database, config(reinvestigation_grace_seconds=0), investigator=provider).run_once()
                assert duplicate["skipped"] == 1 and duplicate["processed"] == 0
                # Reads and even another job's investigation writes remain available.
                with Session(database) as session, session.begin():
                    session.add(Investigation(job_id=load_incidents()[0].job.id))
            finally:
                release.set()
            assert owner.result(timeout=15)["processed"] == 1
        assert calls == [1]


def test_crash_releases_guard_and_restart_finalizes_without_second_agent(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine, 1)
    clock = Clock()
    calls = []

    def crash(*args, **kwargs):
        calls.append(1)
        raise KeyboardInterrupt("simulate process exit")

    with pytest.raises(KeyboardInterrupt):
        Worker(engine, config(reinvestigation_grace_seconds=10), investigator=crash, clock=clock).run_once()
    assert saved(engine, identity, attempt_id)["state"] == RecoveryState.RECOVERY_FAILED
    restarted = Worker(engine, config(reinvestigation_grace_seconds=10), investigator=crash, clock=clock)
    assert restarted.run_once()["processed"] == 0
    clock.advance(11)
    assert restarted.run_once()["processed"] == 1
    result = saved(engine, identity, attempt_id)
    assert result["state"] == RecoveryState.ESCALATED
    assert result["report"]["reinvestigation"]["status"] == "FALLBACK" and calls == [1]


def test_restart_after_commit_before_control_update_does_not_repeat_result(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine)
    worker = Worker(engine, config())
    monkeypatch.setattr(worker, "_save_control", lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        worker.run_once()
    assert saved(engine, identity, attempt_id)["state"] == RecoveryState.RECOVERED
    assert Worker(engine, config()).run_once()["processed"] == 0


def test_transient_errors_are_bounded_durable_and_sanitized(engine, monkeypatch, caplog):
    identity, attempt_id = setup_retry(engine)
    from app import worker as module
    clock = Clock()
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise OperationalError("secret SQL", {}, RuntimeError("secret credentials"))

    monkeypatch.setattr(module, "process_outcome", fail)
    for _ in range(3):
        worker = Worker(engine, config(max_errors=3), clock=clock)
        assert worker.run_once()["errors"] == 1
        assert worker.run_once()["errors"] == 0
        clock.advance(100)
    assert Worker(engine, config(), clock=clock).run_once()["processed"] == 0
    result = saved(engine, identity, attempt_id)
    control = next(f for f in result["findings"] if f.get("type") == "worker_control")
    assert control["errors"] == 3 and control["halted"] is True
    assert result["status"] == "pending" and result["verification"] is None and calls == [1, 1, 1]
    assert "secret" not in caplog.text + json.dumps(control)


def test_transient_error_then_success_resets_error_count(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine)
    from app import worker as module
    real = module.process_outcome
    clock = Clock()
    attempts = []

    def once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError("", {}, RuntimeError("transient"))
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "process_outcome", once)
    worker = Worker(engine, config(), clock=clock)
    assert worker.run_once()["errors"] == 1
    clock.advance(3)
    assert worker.run_once()["processed"] == 1
    control = next(f for f in saved(engine, identity, attempt_id)["findings"] if f.get("type") == "worker_control")
    assert control["errors"] == 0 and control["halted"] is False


def test_unauthorized_attempt_halted_without_job_change(engine):
    identity, attempt_id = setup_retry(engine)
    with Session(engine) as session:
        attempt = session.get(RecoveryAttempt, attempt_id)
        attempt.authorization_evidence = {**attempt.authorization_evidence, "executor": "untrusted"}
        session.commit()
    assert Worker(engine, config()).run_once()["errors"] == 1
    result = saved(engine, identity, attempt_id)
    assert result["status"] == "pending" and result["verification"] is None and result["count"] == 1
    assert Worker(engine, config()).run_once()["processed"] == 0


def test_invalid_schedule_blocks_processing_and_no_success_from_time(engine):
    identity, attempt_id = setup_retry(engine)
    with Session(engine) as session:
        attempt = session.get(RecoveryAttempt, attempt_id)
        audit = dict(attempt.authorization_evidence)
        audit["simulation_schedule"] = {"source": "llm_says_succeeded"}
        attempt.authorization_evidence = audit
        session.commit()
    clock = Clock()
    clock.advance(10_000_000)
    assert Worker(engine, config(), clock=clock).run_once()["errors"] == 1
    assert saved(engine, identity, attempt_id)["outcome"] == "pending"


def test_global_database_outage_bounded_and_shutdown_wait_interruptible(engine, monkeypatch, caplog):
    class Stop:
        def __init__(self):
            self.delays = []
        def is_set(self):
            return False
        def wait(self, delay):
            self.delays.append(delay)
    stop = Stop()
    worker = Worker(engine, config(max_errors=3, retry_seconds=2), stop=stop)
    monkeypatch.setattr(worker, "run_once", lambda: (_ for _ in ()).throw(
        OperationalError("secret", {}, RuntimeError("credentials"))))
    assert worker.run() == 1 and stop.delays == [2, 4]
    assert "secret" not in caplog.text and "credentials" not in caplog.text
    event = Event()
    event.set()
    assert Worker(engine, config(), stop=event).run() == 0


def test_idle_shutdown(engine, monkeypatch):
    stop = Event()
    worker = Worker(engine, config(poll_seconds=3600), stop=stop)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        stop.set()
        assert running.result(timeout=2) == 0


@pytest.mark.parametrize("settings_type,field,value", [
    (WorkerSettings, "poll_seconds", 0), (WorkerSettings, "batch_size", 0),
    (WorkerSettings, "max_errors", 0), (SimulatorSettings, "completion_delay_seconds", -1),
])
def test_worker_and_simulator_configuration_bounds(settings_type, field, value):
    with pytest.raises(ValidationError):
        settings_type(_env_file=None, **{field: value})


def test_separate_python_process_consumes_persisted_retry(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    with independent_database(engine, tmp_path) as database:
        identity, attempt_id = setup_retry(database)
        url = database.url
        if database.dialect.name == "postgresql":
            schema = database.get_execution_options()["schema_translate_map"][None]
            url = url.update_query_dict({"options": f"-csearch_path={schema}"})
        environment = {**os.environ, "WORKER_TEST_URL": url.render_as_string(hide_password=False)}
        code = """
import os
from sqlalchemy import create_engine
from app.worker import Worker
from app.config import WorkerSettings
engine = create_engine(os.environ['WORKER_TEST_URL'])
try:
    stats = Worker(engine, WorkerSettings(_env_file=None)).run_once()
    assert stats['processed'] == 1 and stats['errors'] == 0
finally:
    engine.dispose()
"""
        command = [sys.executable, "-c", code]
        if database.dialect.name == "postgresql":
            environment["DATABASE_URL"] = url.render_as_string(hide_password=False)
            command = [sys.executable, "-m", "app.worker", "--once"]
        result = subprocess.run(command, env=environment, capture_output=True, timeout=20)
        assert result.returncode == 0, "Separate worker process failed (output withheld to protect connection details)"
        assert saved(database, identity, attempt_id)["state"] == RecoveryState.RECOVERED


def test_batch_limit_and_stop_prevents_later_poll(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    first, first_attempt = setup_retry(engine)
    second, second_attempt = setup_retry(engine, 1)
    stop = Event()
    worker = Worker(engine, config(batch_size=1), stop=stop, investigator=unavailable)
    assert worker.run_once()["processed"] == 1
    # SQLite timestamps have second precision; UUID is the stable tie-breaker.
    outcomes = [saved(engine, first, first_attempt)["outcome"],
                saved(engine, second, second_attempt)["outcome"]]
    assert outcomes.count("pending") == 1
    assert sum(value in {"succeeded", "failed"} for value in outcomes) == 1
    worker.settings = config(batch_size=10)
    original_handle = worker._handle

    def stop_after(*args):
        value = original_handle(*args)
        stop.set()
        return value

    monkeypatch.setattr(worker, "_handle", stop_after)
    assert worker.run_once()["processed"] == 1
    assert worker.run_once()["processed"] == 0


def test_graceful_sigterm_in_separate_worker_process(engine, tmp_path):
    import selectors

    with independent_database(engine, tmp_path) as database:
        url = database.url
        if database.dialect.name == "postgresql":
            schema = database.get_execution_options()["schema_translate_map"][None]
            url = url.update_query_dict({"options": f"-csearch_path={schema}"})
        environment = {**os.environ, "WORKER_TEST_URL": url.render_as_string(hide_password=False)}
        code = """
import os, signal
from threading import Event
from sqlalchemy import create_engine
from app.worker import Worker
from app.config import WorkerSettings
stop = Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
engine = create_engine(os.environ['WORKER_TEST_URL'])
print('ready', flush=True)
try:
    raise SystemExit(Worker(engine, WorkerSettings(_env_file=None, poll_seconds=3600), stop=stop).run())
finally:
    engine.dispose()
"""
        command = [sys.executable, "-u", "-c", code]
        real_cli = database.dialect.name == "postgresql"
        if real_cli:
            environment["DATABASE_URL"] = url.render_as_string(hide_password=False)
            environment["WORKER_POLL_SECONDS"] = "3600"
            command = [sys.executable, "-u", "-m", "app.worker"]
        child = subprocess.Popen(command, env=environment,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                stream = child.stderr if real_cli else child.stdout
                selector.register(stream, selectors.EVENT_READ)
                assert selector.select(timeout=10), "Worker subprocess did not start"
                line = stream.readline().strip()
                assert "Worker started" in line if real_cli else line == "ready"
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=5)
            assert child.returncode == 0, "Worker subprocess did not shut down cleanly"
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


def test_rejected_investigation_never_enters_worker_queue(client, engine):
    identity = client.post("/investigations", json={"job_id": str(load_incidents()[2].job.id)}).json()["id"]
    client.post(f"/investigations/{identity}/recovery")
    assert Worker(engine, config()).run_once() == {"processed": 0, "skipped": 0, "errors": 0}
    assert client.get(f"/investigations/{identity}").json()["recovery_state"] == "ESCALATED"


def test_unknown_source_after_readiness_is_halted_not_assumed_success(engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    identity, attempt_id = setup_retry(engine)
    from app import simulator
    monkeypatch.setattr(simulator, "retry_fixture", lambda job_id: (_ for _ in ()).throw(
        OutcomeConflict("Authoritative result missing")))
    assert Worker(engine, config()).run_once()["errors"] == 1
    result = saved(engine, identity, attempt_id)
    assert result["outcome"] == "pending" and result["verification"] is None


def test_hard_process_exit_releases_guard_and_restart_uses_fallback(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    with independent_database(engine, tmp_path) as database:
        identity, attempt_id = setup_retry(database, 1)
        url = database.url
        if database.dialect.name == "postgresql":
            schema = database.get_execution_options()["schema_translate_map"][None]
            url = url.update_query_dict({"options": f"-csearch_path={schema}"})
        environment = {**os.environ, "WORKER_TEST_URL": url.render_as_string(hide_password=False)}
        code = """
import os
from sqlalchemy import create_engine
from app.worker import Worker
from app.config import WorkerSettings

def crash(*args, **kwargs):
    os._exit(77)  # No finally handlers or connection cleanup run.

engine = create_engine(os.environ['WORKER_TEST_URL'])
Worker(engine, WorkerSettings(_env_file=None), investigator=crash).run_once()
"""
        child = subprocess.run([sys.executable, "-c", code], env=environment,
                               capture_output=True, timeout=20)
        assert child.returncode == 77, "Worker failed to reach committed reinvestigation claim"
        assert saved(database, identity, attempt_id)["state"] == RecoveryState.RECOVERY_FAILED
        clock = Clock()
        clock.advance(901)
        restarted = Worker(database, config(), clock=clock, investigator=unavailable)
        deadline = monotonic() + 3
        while restarted.run_once()["processed"] == 0:
            assert monotonic() < deadline, "Crashed process did not release its guard"
            Event().wait(0.05)
        result = saved(database, identity, attempt_id)
        assert result["state"] == RecoveryState.ESCALATED and result["count"] == 1
        assert result["report"]["reinvestigation"]["status"] == "FALLBACK"
