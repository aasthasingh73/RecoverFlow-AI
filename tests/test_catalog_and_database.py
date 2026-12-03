from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from app.catalog import load_incidents, load_runbooks, seed_incidents
from app.config import Settings
from app.database import Base
from app.models import Investigation, Job, RecoveryAttempt


def test_catalog_has_four_deterministic_synthetic_incidents():
    incidents = load_incidents()
    runbooks = {book.id: book for book in load_runbooks()}
    assert incidents == load_incidents()
    assert [incident.scenario for incident in incidents] == ["A", "B", "C", "D"]
    assert len({incident.job.id for incident in incidents}) == 4
    for incident in incidents:
        job = incident.job
        book = runbooks[incident.runbook_id]
        assert job.failure_details["synthetic"] is True
        assert job.failure_details["error_code"] in book.error_codes
        assert set(job.failure_details["evidence_log_ids"]) <= {entry.id for entry in job.logs}
        assert incident.expected_resolution.recovery_permitted == bool(book.authorized_actions)
        assert book.on_unmet_preconditions == "escalate"
        assert "expected_resolution" not in job.failure_details
    a, b, c, d = (incident.expected_resolution for incident in incidents)
    assert (a.retry_succeeds, a.verification_passes, a.final_status) == (True, True, "recovered")
    assert (b.retry_succeeds, b.verification_passes, b.final_status) == (False, False, "escalated")
    assert c.retry_succeeds is None and d.retry_succeeds is None
    assert c.final_status == d.final_status == "escalated"
    assert incidents[3].job.failure_details["evidence_gaps"]


def test_recovery_runbook_is_bounded_and_requires_evidence():
    book = next(book for book in load_runbooks() if book.id == "stale-workspace-lock")
    assert len(book.authorized_actions) == 1
    action = book.authorized_actions[0]
    assert action.max_attempts == 1
    assert action.scope == "synthetic_job_workspace_only"
    assert action.steps == ["remove_stale_workspace_lock", "retry_job_once"]
    assert action.on_failure == "escalate"
    assert {condition.field: condition.equals for condition in action.preconditions} == {
        "job.status": "failed",
        "job.failure_details.error_code": "STALE_WORKSPACE_LOCK",
        "job.failure_details.synthetic": True,
        "job.failure_details.stale_lock_confirmed": True,
        "job.failure_details.active_worker_count": 0,
        "job.failure_details.input_validated": True,
        "recovery_attempt_count": 0,
    }


def test_seed_is_idempotent_and_preserves_existing_work(session):
    assert seed_incidents(session) == 4
    session.commit()
    job = session.get(Job, load_incidents()[0].job.id)
    job.name = "locally-modified-synthetic-job"
    job.status = "succeeded"
    session.commit()
    assert seed_incidents(session) == 0
    session.commit()
    session.refresh(job)
    assert job.name == "locally-modified-synthetic-job"
    assert job.status == "succeeded"
    assert session.scalar(select(func.count()).select_from(Job)) == 4
    assert session.scalar(select(func.count()).select_from(Investigation)) == 0
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


def test_investigation_foreign_key_rejects_missing_job(session):
    session.add(Investigation(job_id=uuid4()))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_recovery_foreign_key_rejects_missing_investigation(session):
    session.add(RecoveryAttempt(
        investigation_id=uuid4(), approved_action="cleanup_workspace_and_retry",
        runbook_id="stale-workspace-lock", runbook_version=1, authorization_evidence={},
    ))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_database_rejects_invalid_status(session):
    # Fit VARCHAR(9) so PostgreSQL reaches the status CHECK constraint.
    session.add(Job(name="synthetic-invalid-status", status="invalid"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_postgres_schema_uses_uuid_jsonb_and_timezone_timestamps():
    statements = "\n".join(str(CreateTable(table).compile(dialect=postgresql.dialect())) for table in Base.metadata.sorted_tables)
    assert "UUID" in statements
    assert "JSONB" in statements
    assert "TIMESTAMP WITH TIME ZONE" in statements
    assert "FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE RESTRICT" in statements
    assert "FOREIGN KEY(investigation_id) REFERENCES investigations (id) ON DELETE RESTRICT" in statements


def test_configuration_requires_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_configuration_reads_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://dev@localhost/recoverflow")
    monkeypatch.setenv("APP_NAME", "Synthetic test service")
    settings = Settings(_env_file=None)
    assert settings.app_name == "Synthetic test service"
    assert settings.database_url.path == "/recoverflow"


def test_configuration_rejects_non_postgres_database():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="sqlite:///local.db")


@pytest.mark.parametrize("scheme", ["postgresql", "postgresql+psycopg2", "postgresql+asyncpg"])
def test_configuration_rejects_uninstalled_or_async_drivers(scheme):
    with pytest.raises(ValidationError, match="postgresql\\+psycopg"):
        Settings(_env_file=None, database_url=f"{scheme}://dev@localhost/recoverflow")
