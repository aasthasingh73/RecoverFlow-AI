from datetime import datetime, timedelta, timezone
import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import cli
from app.catalog import load_incidents, load_supported_jobs, seed_demo_jobs, seed_incidents
from app.config import Settings, WorkerSettings
from app.database import get_session
from app.demo import SCENARIOS, start_demo
from app.investigator import InvestigationError, investigate_existing
from app.logging_config import JsonFormatter
from app.mock_agent import mock_agent
from app.models import Investigation, Job, RecoveryAttempt
from app.outcomes import OutcomeRequest, finalize_failed_recovery, process_outcome
from app.simulator import OutcomeConflict
from app.worker import Worker
from test_outcomes import setup_retry
from test_recovery import save_proposal


def client_request(client):
    def request(method, path, payload=None):
        response = client.request(method, path, json=payload)
        assert response.status_code in {200, 201}, response.text
        return response.json()
    return request


def test_all_four_final_demonstrations_use_real_api_tool_loop_policy_and_worker(client, engine, monkeypatch):
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "0")
    monkeypatch.setenv("REINVESTIGATION_MODE", "mock")
    with Session(engine) as session, session.begin():
        seed_demo_jobs(session)
    request = client_request(client)
    demonstrations = {letter: start_demo(letter, engine=engine, request=request) for letter in "ABCD"}
    assert demonstrations["A"]["state"] == "AWAITING_RETRY_RESULT"
    assert demonstrations["B"]["state"] == "AWAITING_RETRY_RESULT"
    assert demonstrations["C"]["state"] == "ESCALATED"
    assert demonstrations["D"]["state"] == "AWAITING_RETRY_RESULT"
    worker = Worker(engine, WorkerSettings(_env_file=None))
    assert worker.run_once()["processed"] == 3
    final = {letter: request("GET", f"/investigations/{item['investigation_id']}") for letter, item in demonstrations.items()}
    assert final["A"]["recovery_state"] == "RECOVERED"
    assert final["A"]["final_report"]["verified_outcome"]["passed"] is True
    assert final["B"]["recovery_state"] == "ESCALATED"
    assert final["B"]["final_report"]["reinvestigation"]["status"] == "COMPLETED"
    assert final["B"]["final_report"]["reinvestigation"]["model"] == "scripted-offline-demo"
    assert len([f for f in final["B"]["findings"] if f.get("type") == "reinvestigation_claim"]) == 1
    assert final["C"]["recovery_attempts"] == []
    assert final["C"]["final_report"]["runbook"]["id"] == "invalid-input"
    assert request("GET", f"/jobs/{SCENARIOS['C']}")["status"] == "failed"
    assert final["D"]["recovery_state"] == "AWAITING_RETRY_RESULT" and final["D"]["final_report"] is None
    assert request("GET", f"/jobs/{SCENARIOS['D']}")["status"] == "running"
    # Starting/reading the demo again cannot create another investigation or attempt.
    for letter in "ABCD":
        repeated = start_demo(letter, engine=engine, request=request)
        assert repeated["investigation_id"] == demonstrations[letter]["investigation_id"]
    future = lambda: datetime.now(timezone.utc) + timedelta(days=30)
    assert Worker(engine, WorkerSettings(_env_file=None), clock=future).run_once()["processed"] == 1
    assert request("GET", f"/jobs/{SCENARIOS['D']}")["status"] == "running"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 3
        assert session.scalar(select(func.count()).select_from(Investigation)) == 4
        assert len(load_incidents()) == 4  # Preserve the original unknown-failure fixture.
        assert len(load_supported_jobs()) == 5


def test_bootstrap_is_insert_only_and_keeps_original_seed_contract(engine, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Settings", lambda: SimpleNamespace(database_url="unused"))
    monkeypatch.setattr(cli, "make_engine", lambda url: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cli", "bootstrap"])
    cli.main()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 5
        job = session.get(Job, SCENARIOS["A"])
        job.status = "succeeded"
        session.commit()
    cli.main()
    with Session(engine) as session:
        assert session.get(Job, SCENARIOS["A"]).status == "succeeded"
        assert session.scalar(select(func.count()).select_from(Job)) == 5
        assert seed_incidents(session) == 0 and seed_demo_jobs(session) == 0
    assert "inserted 0" in capsys.readouterr().out


def test_mock_cli_does_not_initialize_network_provider_or_minilm(engine, monkeypatch, capsys):
    import app.llm
    import app.embeddings
    with Session(engine) as session:
        seed_incidents(session)
        session.commit()
        identity = save_proposal(session)
        investigation = session.get(Investigation, identity)
        investigation.findings = []
        session.commit()
    def forbidden(*args, **kwargs):
        raise AssertionError("A mock demonstration must never initialize a network provider or MiniLM")
    monkeypatch.setattr(app.llm, "OpenRouterBackend", forbidden)
    monkeypatch.setattr(app.embeddings, "LocalEmbeddings", forbidden)
    monkeypatch.setattr(cli, "Settings", lambda: SimpleNamespace(database_url="unused"))
    monkeypatch.setattr(cli, "make_engine", lambda url: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cli", "investigate", str(identity), "--mock"])
    cli.main()
    assert "Offline mock findings saved" in capsys.readouterr().out
    with Session(engine) as session:
        finding = session.get(Investigation, identity).findings[0]
        assert finding["tool_calls"] == 3
        assert finding["model"] == "scripted-offline-demo" and finding["execution_authorized"] is False
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


@pytest.mark.parametrize("status", ["escalated", "recovered"])
def test_closed_investigation_rejects_new_initial_diagnosis_before_provider(engine, status):
    with Session(engine) as session:
        seed_incidents(session)
        investigation = Investigation(job_id=SCENARIOS["A"], status=status, final_report={"original": True})
        session.add(investigation)
        session.commit()
        identity = investigation.id
    agent = Mock()
    with Session(engine) as session, pytest.raises(InvestigationError, match="open failed job"):
        investigate_existing(identity, session=session, agent=agent, model="unused")
    agent.run.assert_not_called()
    with Session(engine) as session:
        assert session.get(Investigation, identity).final_report == {"original": True}


def test_concurrent_case_closure_discards_model_output(engine):
    with Session(engine) as session:
        seed_incidents(session)
        session.commit()
        identity = save_proposal(session)
    with mock_agent() as agent:
        original = agent.run
        def close_during_model(job_id, *, session):
            result = original(job_id, session=session)
            investigation = session.get(Investigation, identity)
            investigation.status = "escalated"
            session.flush()
            return result
        agent.run = close_during_model
        with Session(engine) as session, session.begin(), pytest.raises(InvestigationError, match="open failed job"):
            investigate_existing(identity, session=session, agent=agent, model="offline")


def test_finalization_rejects_changed_verified_failure_evidence(engine):
    identity, attempt_id = setup_retry(engine, 1)
    def crash(*args, **kwargs):
        raise KeyboardInterrupt()
    with Session(engine) as session, pytest.raises(KeyboardInterrupt):
        process_outcome(identity, OutcomeRequest(attempt_id=attempt_id, phase="completed"),
                        session=session, investigator=crash)
    with Session(engine) as session:
        investigation = session.get(Investigation, identity)
        job = session.get(Job, investigation.job_id)
        job.failure_details = {**job.failure_details, "changed": True}
        session.commit()
    with Session(engine) as session, pytest.raises(OutcomeConflict, match="evidence changed"):
        finalize_failed_recovery(identity, attempt_id, session=session)
    with Session(engine) as session:
        assert session.get(Investigation, identity).final_report is None


def test_database_errors_have_meaningful_sanitized_http_response(client):
    session = Mock()
    session.get.side_effect = OperationalError("secret SQL", {}, RuntimeError("secret credentials"))
    client.app.dependency_overrides[get_session] = lambda: session
    response = client.get(f"/jobs/{SCENARIOS['A']}")
    assert response.status_code == 503
    assert "secret" not in response.text


def test_runtime_config_error_rolls_back_authorization_and_does_not_echo_input(client, engine, monkeypatch):
    with Session(engine) as session:
        identity = save_proposal(session)
    monkeypatch.setenv("SIMULATOR_COMPLETION_DELAY_SECONDS", "secret-invalid-value")
    response = client.post(f"/investigations/{identity}/recovery")
    assert response.status_code == 503 and "secret" not in response.text
    with Session(engine) as session:
        assert session.get(Job, SCENARIOS["A"]).status == "failed"
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


def test_request_validation_does_not_echo_arbitrary_sensitive_input(client):
    response = client.post("/investigations", json={"job_id": "invalid", "api_key": "secret-value"})
    assert response.status_code == 422 and "secret-value" not in response.text
    assert response.json()["detail"][0]["loc"]


def test_container_host_override_keeps_url_encoded_password():
    from sqlalchemy.engine import make_url
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://dev:p%40ss%3Aword@localhost:5440/demo",
                        database_host="postgres", database_port=5432)
    url = make_url(str(settings.database_url))
    assert (url.host, url.port, url.username, url.password, url.database) == ("postgres", 5432, "dev", "p@ss:word", "demo")


def test_structured_logs_keep_event_fields_and_omit_exception_text():
    logger = logging.getLogger("app.integration_test")
    record = logger.makeRecord(logger.name, logging.INFO, "", 1, "api_response", (), None,
                               extra={"event_fields": {"status": 200, "investigation_id": "offline-id"}})
    value = json.loads(JsonFormatter().format(record))
    assert value["event"] == "api_response" and value["status"] == 200 and value["timestamp"]
    assert "exception" not in value


def test_live_reinvestigation_requires_explicit_mode_and_key(monkeypatch):
    from app.reinvestigation import reinvestigate
    from pydantic import ValidationError
    import app.llm
    monkeypatch.setenv("REINVESTIGATION_MODE", "live")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    real_settings = app.llm.LLMSettings
    monkeypatch.setattr(app.llm, "LLMSettings", lambda: real_settings(_env_file=None))
    with pytest.raises(ValidationError):
        reinvestigate(SCENARIOS["A"], {}, session=Mock())
