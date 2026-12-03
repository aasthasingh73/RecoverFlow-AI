from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.database import get_session
from app.models import Investigation, Job, JobStatus, RecoveryAttempt, RecoveryOutcome

JOB_A = "00000000-0000-4000-8000-000000000001"


def test_health_checks_database(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_health_does_not_expose_database_error(client):
    unavailable = Mock()
    unavailable.execute.side_effect = OperationalError("SELECT 1", {}, Exception("secret connection details"))
    client.app.dependency_overrides[get_session] = lambda: unavailable
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unhealthy", "database": "unavailable"}
    assert "secret" not in response.text


@pytest.mark.parametrize("number", [1, 2, 3, 4])
def test_get_synthetic_job(client, number):
    job_id = f"00000000-0000-4000-8000-{number:012d}"
    response = client.get(f"/jobs/{job_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == job_id
    assert body["status"] == "failed"
    assert body["failure_details"]["synthetic"] is True
    assert all({"id", "timestamp", "level", "event", "message", "details"} <= entry.keys() for entry in body["logs"])


@pytest.mark.parametrize("number", [1, 2, 3, 4])
def test_create_and_read_pending_investigation_without_recovery(client, session, number):
    job_id = f"00000000-0000-4000-8000-{number:012d}"
    before = client.get(f"/jobs/{job_id}").json()
    response = client.post("/investigations", json={"job_id": job_id})
    assert response.status_code == 201
    body = response.json()
    UUID(body["id"])
    assert body["job_id"] == job_id
    assert body["status"] == "pending"
    assert body["findings"] == []
    assert body["final_report"] is None
    assert body["recovery_attempts"] == []
    assert body["created_at"] and body["updated_at"]
    assert client.get(f'/investigations/{body["id"]}').json() == body
    assert client.get(f"/jobs/{job_id}").json() == before
    assert session.scalar(select(func.count()).select_from(Investigation)) == 1
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


@pytest.mark.parametrize("path", ["/jobs", "/investigations"])
def test_missing_resource(client, path):
    assert client.get(f"{path}/{uuid4()}").status_code == 404


@pytest.mark.parametrize("path", ["/jobs/not-a-uuid", "/investigations/not-a-uuid"])
def test_invalid_path_id(client, path):
    assert client.get(path).status_code == 422


def test_create_for_missing_job(client):
    assert client.post("/investigations", json={"job_id": str(uuid4())}).status_code == 404


@pytest.mark.parametrize("payload", [{}, {"job_id": "invalid"}, {"job_id": JOB_A, "status": "recovered"}])
def test_create_rejects_invalid_input(client, session, payload):
    assert client.post("/investigations", json=payload).status_code == 422
    assert session.scalar(select(func.count()).select_from(Investigation)) == 0


@pytest.mark.parametrize("job_status", [JobStatus.PENDING, JobStatus.RUNNING, JobStatus.SUCCEEDED])
def test_create_rejects_non_failed_job(client, session, job_status):
    job = Job(name="synthetic-non-failed", status=job_status)
    session.add(job)
    session.commit()
    response = client.post("/investigations", json={"job_id": str(job.id)})
    assert response.status_code == 409
    assert session.scalar(select(func.count()).select_from(Investigation)) == 0


def test_read_persisted_report_and_recovery_evidence(client, session):
    # Set up future result data directly; no recovery execution is implemented.
    investigation = Investigation(
        job_id=UUID(JOB_A), status="escalated",
        findings=[{"summary": "Synthetic retry failed", "log_ids": ["A-003"]}],
        final_report={"summary": "Manual review required", "evidence": [{"log_id": "A-003"}]},
    )
    session.add(investigation)
    session.flush()
    attempt = RecoveryAttempt(
        investigation_id=investigation.id, approved_action="cleanup_workspace_and_retry",
        runbook_id="stale-workspace-lock", runbook_version=1,
        authorization_evidence={"log_ids": ["A-002"], "preconditions_satisfied": True},
        outcome=RecoveryOutcome.FAILED, outcome_details="Synthetic verification failure",
        verification_results={"passed": False, "log_ids": ["A-003"]},
    )
    session.add(attempt)
    session.commit()
    body = client.get(f"/investigations/{investigation.id}").json()
    assert body["status"] == "escalated"
    assert body["findings"] == investigation.findings
    assert body["final_report"] == investigation.final_report
    assert body["recovery_attempts"][0]["verification_results"] == attempt.verification_results
    assert body["recovery_attempts"][0]["authorization_evidence"] == attempt.authorization_evidence
