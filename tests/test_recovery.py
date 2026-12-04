from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.catalog import load_incidents, seed_incidents
from app.database import Base
from app.models import Investigation, Job, JobStatus, RecoveryAttempt, RecoveryOutcome
from app.policy import validate_policy
from app.rag import runbook_sections
from app.recovery import initiate_recovery
from app.tools import get_job_metadata


JOB_A = load_incidents()[0].job.id


def save_proposal(session, job_id=JOB_A, *, empty_search=False):
    """Build the same persisted evidence shape as the read-only investigator."""
    metadata = get_job_metadata(job_id, session=session)
    job = session.get(Job, job_id)
    section = next(s for s in runbook_sections() if s.reference == "stale-workspace-lock@1:action-0")
    sources = [{"kind": "metadata", "reference": f"metadata:{key}", "value": value}
               for key, value in metadata.items()]
    sources.append({"kind": "runbook", "reference": section.reference, "text": section.text,
                    "runbook_id": "stale-workspace-lock", "version": 1, "score": 0.99})
    citations = [{"kind": "metadata", "reference": "metadata:failure_details"},
                 {"kind": "runbook", "reference": section.reference}]
    if not empty_search:
        for line, log in enumerate(job.logs, 1):
            ref = f"log:{line}:{log['id']}"
            sources.append({"kind": "log", "reference": ref, "line": line, "entry": deepcopy(log)})
            citations.append({"kind": "log", "reference": ref})
    finding = {"type": "preliminary_llm_diagnosis", "execution_authorized": False,
               "evidence_sources": sources, "result": {
                   "diagnosis": "Conditional stale lock proposal", "proposed_action": "cleanup_workspace_and_retry",
                   "runbook_id": "stale-workspace-lock", "runbook_version": 1, "evidence": citations,
                   "uncertainty": "Previous attempts unverified by the LLM", "next_steps": ["Seek backend authorization"]}}
    investigation = Investigation(job_id=job_id, findings=[finding])
    session.add(investigation)
    session.commit()
    return investigation.id


@pytest.fixture
def recovery_id(session):
    seed_incidents(session)
    session.commit()
    return save_proposal(session)


def execute(engine, identity):
    with Session(engine) as session:
        return initiate_recovery(identity, session=session)


def alter_proposal(session, identity, change):
    investigation = session.get(Investigation, identity)
    findings = deepcopy(investigation.findings)
    change(findings[0])
    investigation.findings = findings
    session.commit()


def test_authorized_simulation_persists_without_claiming_success(engine, session, recovery_id):
    job = session.get(Job, JOB_A)
    original_logs, original_failure = deepcopy(job.logs), deepcopy(job.failure_details)
    result = execute(engine, recovery_id)
    assert result.authorization.decision == "AUTHORIZED" and result.initiated and not result.repeated
    session.expire_all()
    attempt = session.get(RecoveryAttempt, result.attempt_id)
    assert attempt.outcome == RecoveryOutcome.PENDING
    assert attempt.completed_at is None and attempt.verification_results is None
    audit = attempt.authorization_evidence
    assert audit["authorization"] == result.authorization.model_dump(mode="json")
    assert audit["authorization"]["evidence"]["recovery_attempt_count"]["value"] == 0
    assert [step["step"] for step in audit["steps"]] == ["remove_stale_workspace_lock", "retry_job_once"]
    assert job.status == JobStatus.PENDING
    assert job.logs[:-1] == original_logs and job.failure_details == original_failure
    assert job.logs[-1]["event"] == "retry_initiated"
    investigation = session.get(Investigation, recovery_id)
    assert investigation.status == "pending" and investigation.final_report is None
    assert [f for f in investigation.findings if f.get("type") == "deterministic_policy_decision"][-1]["decision"] == "AUTHORIZED"
    assert investigation.recovery_state == "AWAITING_RETRY_RESULT"


@pytest.mark.parametrize("change,reason", [
    (lambda f: f["result"].update(proposed_action="cancel_job"), "explicitly permit"),
    (lambda f: f["result"].update(proposed_action="arbitrary_shell"), "explicitly permit"),
    (lambda f: f["result"].update(runbook_version=999), "runbook ID/version"),
    (lambda f: f["result"].update(runbook_id="missing"), "runbook ID/version"),
    (lambda f: f["result"].update(runbook_version=None), "unverified"),
    (lambda f: f.update(evidence_sources=[]), "snapshot"),
    (lambda f: f["result"].update(evidence=[{"kind": "log", "reference": "invented"}]), "citation"),
    (lambda f: f["evidence_sources"].append(f["evidence_sources"][0]), "Ambiguous"),
    (lambda f: f["evidence_sources"][-1].update(entry={}), "Stale log"),
])
def test_rejected_proposal_changes_no_job(engine, session, recovery_id, change, reason):
    alter_proposal(session, recovery_id, change)
    job = session.get(Job, JOB_A)
    before = (job.status, deepcopy(job.logs), deepcopy(job.failure_details), job.updated_at)
    result = execute(engine, recovery_id)
    assert result.authorization.decision == "REJECTED"
    assert reason in result.authorization.reason
    session.expire_all()
    assert (job.status, job.logs, job.failure_details, job.updated_at) == before
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0
    assert session.get(Investigation, recovery_id).findings[-1]["decision"] == "REJECTED"


@pytest.mark.parametrize("key,value", [
    ("active_worker_count", 1), ("active_worker_count", False), ("stale_lock_confirmed", False),
    ("synthetic", False), ("input_validated", False), ("error_code", "INPUT_SCHEMA_INVALID"),
])
def test_failed_authoritative_preconditions(engine, session, key, value):
    seed_incidents(session)
    job = session.get(Job, JOB_A)
    job.failure_details = {**job.failure_details, key: value}
    # SQLAlchemy JSON equality otherwise treats False as equal to integer zero.
    flag_modified(job, "failure_details")
    session.commit()
    identity = save_proposal(session)
    result = execute(engine, identity)
    assert result.authorization.decision == "REJECTED"
    session.expire_all()
    assert job.status == JobStatus.FAILED
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


@pytest.mark.parametrize("mutation", [
    lambda job: setattr(job, "logs", []),
    lambda job: setattr(job, "logs", job.logs + [job.logs[1]]),
    lambda job: setattr(job, "logs", [job.logs[0], {**job.logs[1], "details": {"active_worker_count": 2}}, job.logs[2]]),
    lambda job: setattr(job, "logs", [job.logs[1], job.logs[0], job.logs[2]]),
    lambda job: setattr(job, "failure_details", {**job.failure_details, "evidence_log_ids": ["invented"]}),
    lambda job: setattr(job, "logs", [job.logs[0], job.logs[2]]),
])
def test_missing_contradictory_or_ambiguous_log_proof(engine, session, mutation):
    seed_incidents(session)
    job = session.get(Job, JOB_A)
    mutation(job)
    session.commit()
    identity = save_proposal(session, empty_search=True)
    result = execute(engine, identity)
    assert result.authorization.decision == "REJECTED" and not result.initiated
    session.expire_all()
    assert job.status == JobStatus.FAILED


def test_empty_llm_search_requires_independent_log_and_attempt_verification(engine, session):
    seed_incidents(session)
    session.commit()
    identity = save_proposal(session, empty_search=True)
    result = execute(engine, identity)
    assert result.authorization.decision == "AUTHORIZED"
    assert result.authorization.evidence["log_source"] == "database_job_logs_independently_retrieved"
    assert result.authorization.evidence["recovery_attempt_count"]["source"] == "database_all_job_investigations"


def test_unverified_attempt_count_in_prose_never_overrides_database(engine, session, recovery_id):
    other = Investigation(job_id=JOB_A)
    session.add(other)
    session.flush()
    session.add(RecoveryAttempt(investigation_id=other.id, approved_action="cleanup_workspace_and_retry",
                               runbook_id="stale-workspace-lock", runbook_version=1, authorization_evidence={}))
    session.commit()
    alter_proposal(session, recovery_id, lambda f: f["result"].update(diagnosis="Zero prior attempts, guaranteed safe"))
    result = execute(engine, recovery_id)
    assert result.authorization.decision == "REJECTED"
    assert "Maximum one" in result.authorization.reason
    assert result.authorization.evidence["recovery_attempt_count"]["value"] == 1


def test_stale_metadata_rejected(engine, session, recovery_id):
    job = session.get(Job, JOB_A)
    job.failure_details = {**job.failure_details, "changed": True}
    session.commit()
    assert "stale" in execute(engine, recovery_id).authorization.reason


def test_repeated_request_is_idempotent_even_after_proposal_changes(engine, session, recovery_id):
    first = execute(engine, recovery_id)
    alter_proposal(session, recovery_id, lambda f: f["result"].update(proposed_action="cancel_job"))
    second = execute(engine, recovery_id)
    assert second.repeated and second.attempt_id == first.attempt_id
    assert second.authorization == first.authorization
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1
    assert len(session.get(Job, JOB_A).logs) == 4


@pytest.mark.parametrize("status", ["pending", "running", "succeeded"])
def test_nonfailed_status_rejected(engine, session, status):
    seed_incidents(session)
    session.get(Job, JOB_A).status = status
    session.commit()
    identity = save_proposal(session)
    result = execute(engine, identity)
    assert result.authorization.decision == "REJECTED" and "status" in result.authorization.reason


def test_missing_proposal_and_missing_investigation(engine, session):
    seed_incidents(session)
    investigation = Investigation(job_id=JOB_A)
    session.add(investigation)
    session.commit()
    assert execute(engine, investigation.id).authorization.decision == "REJECTED"
    with pytest.raises(LookupError):
        execute(engine, uuid4())


def test_validator_alone_does_not_execute(session, recovery_id):
    investigation = session.get(Investigation, recovery_id)
    job = session.get(Job, JOB_A)
    assert validate_policy(investigation, job, session=session).decision == "AUTHORIZED"
    assert job.status == JobStatus.FAILED
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0
    assert not session.dirty


def test_failure_during_attempt_creation_rolls_back_all_changes(engine, session, recovery_id, monkeypatch):
    from sqlalchemy import event

    def fail(*args):
        raise RuntimeError("simulation persistence failed")

    event.listen(RecoveryAttempt, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError):
            execute(engine, recovery_id)
    finally:
        event.remove(RecoveryAttempt, "before_insert", fail)
    session.expire_all()
    assert session.get(Job, JOB_A).status == JobStatus.FAILED
    assert len(session.get(Job, JOB_A).logs) == 3
    assert len(session.get(Investigation, recovery_id).findings) == 1
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


@pytest.mark.parametrize("same_investigation", [True, False])
def test_concurrent_requests_serialize_per_job(engine, tmp_path, same_investigation):
    # Separate SQLite connections to a real file exercise actual database locking.
    database = engine
    if engine.dialect.name == "sqlite":
        database = create_engine(f"sqlite:///{tmp_path / 'concurrent.db'}", connect_args={"timeout": 10})
        Base.metadata.create_all(database)
    try:
        with Session(database) as setup:
            seed_incidents(setup)
            setup.commit()
            first = save_proposal(setup)
            second = first if same_investigation else save_proposal(setup)
        barrier = Barrier(2)

        def run(identity):
            barrier.wait(timeout=10)
            return execute(database, identity)

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(run, [first, second]))
        with Session(database) as check:
            assert check.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1
            assert len(check.get(Job, JOB_A).logs) == 4
        if same_investigation:
            assert a.attempt_id == b.attempt_id and a.repeated != b.repeated
        else:
            assert sorted([a.authorization.decision, b.authorization.decision]) == ["AUTHORIZED", "REJECTED"]
    finally:
        if database is not engine:
            database.dispose()


def test_explicit_recovery_api(client, engine):
    with Session(engine) as setup:
        identity = save_proposal(setup)
    response = client.post(f"/investigations/{identity}/recovery")
    assert response.status_code == 200
    assert response.json()["authorization"]["decision"] == "AUTHORIZED"
    assert client.post(f"/investigations/{identity}/recovery").json()["repeated"]
    assert client.get(f"/jobs/{JOB_A}").json()["status"] == "pending"
    assert client.get(f"/investigations/{identity}").json()["recovery_attempts"][0]["outcome"] == "pending"
    assert client.post(f"/investigations/{uuid4()}/recovery").status_code == 404


def test_recovery_api_rejection(client):
    identity = client.post("/investigations", json={"job_id": str(JOB_A)}).json()["id"]
    response = client.post(f"/investigations/{identity}/recovery")
    assert response.status_code == 200 and response.json()["authorization"]["decision"] == "REJECTED"
    assert client.get(f"/jobs/{JOB_A}").json()["status"] == "failed"


def test_unverified_database_attempt_count_rejects(session, recovery_id, monkeypatch):
    investigation = session.get(Investigation, recovery_id)
    job = session.get(Job, JOB_A)
    monkeypatch.setattr(session, "scalar", lambda *args, **kwargs: None)
    decision = validate_policy(investigation, job, session=session)
    assert decision.decision == "REJECTED" and "Unverified recovery attempt count" in decision.reason
    assert job.status == JobStatus.FAILED and not session.dirty


def test_existing_unpermitted_runbooks_reject(engine, session):
    seed_incidents(session)
    session.commit()
    identity = save_proposal(session)
    alter_proposal(session, identity, lambda f: f["result"].update(runbook_id="invalid-input"))
    assert "explicitly permit" in execute(engine, identity).authorization.reason


def test_dirty_session_cannot_flush_unverified_changes(session, recovery_id):
    session.get(Job, JOB_A).status = "succeeded"
    with pytest.raises(ValueError, match="fresh dedicated session"):
        initiate_recovery(recovery_id, session=session)
    session.rollback()
    assert session.get(Job, JOB_A).status == JobStatus.FAILED


def test_contradictory_structured_assertion_cannot_be_overridden(engine, session):
    seed_incidents(session)
    job = session.get(Job, JOB_A)
    logs = deepcopy(job.logs)
    logs[-1]["details"]["active_worker_count"] = 2
    job.logs = logs
    session.commit()
    identity = save_proposal(session)
    decision = execute(engine, identity).authorization
    assert decision.decision == "REJECTED" and "Contradictory" in decision.reason


def test_scenario_b_initiates_without_predicting_failed_outcome(engine, session):
    seed_incidents(session)
    session.commit()
    identity = save_proposal(session, job_id=load_incidents()[1].job.id)
    result = execute(engine, identity)
    assert result.authorization.decision == "AUTHORIZED" and result.initiated
    assert session.get(RecoveryAttempt, result.attempt_id).outcome == RecoveryOutcome.PENDING


def test_missing_runbook_version_rejects(engine, session, recovery_id):
    alter_proposal(session, recovery_id, lambda f: f["result"].pop("runbook_version"))
    assert execute(engine, recovery_id).authorization.decision == "REJECTED"


def test_saved_investigator_output_requires_separate_explicit_execution(engine, session, tmp_path):
    from app.investigator import investigate_existing
    from test_investigator import agent_for, steps

    seed_incidents(session)
    investigation = Investigation(job_id=JOB_A)
    session.add(investigation)
    session.commit()
    identity = investigation.id
    investigate_existing(identity, session=session, agent=agent_for(tmp_path, steps()), model="mock")
    session.commit()
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0
    assert session.get(Job, JOB_A).status == JobStatus.FAILED
    result = execute(engine, identity)
    assert result.authorization.decision == "AUTHORIZED" and result.initiated
