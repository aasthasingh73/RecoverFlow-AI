from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.catalog import load_incidents, seed_incidents
from app.database import Base
from app.models import Investigation, Job, RecoveryAttempt, RecoveryOutcome, RecoveryState
from app.outcomes import OutcomeRequest, finalize_failed_recovery, process_outcome
from app.recovery import initiate_recovery
from app.simulator import OutcomeConflict, observe_retry, retry_fixture
from test_recovery import save_proposal
from test_investigator import agent_for, call, diagnosis, steps


def setup_retry(engine, scenario=0):
    with Session(engine) as session:
        seed_incidents(session)
        session.commit()
        identity = save_proposal(session, job_id=load_incidents()[scenario].job.id)
    with Session(engine) as session:
        result = initiate_recovery(identity, session=session)
    assert result.initiated
    return identity, result.attempt_id


def unavailable(*args, **kwargs):
    raise RuntimeError("secret provider details must never appear")


def process(engine, identity, attempt_id, phase="completed", investigator=unavailable):
    with Session(engine) as session:
        return process_outcome(identity, OutcomeRequest(attempt_id=attempt_id, phase=phase),
                               session=session, investigator=investigator)


def test_verified_success_complete_report_and_duplicate_idempotence(engine):
    identity, attempt_id = setup_retry(engine)
    with Session(engine) as session:
        assert session.get(Investigation, identity).recovery_state == RecoveryState.AWAITING_RETRY_RESULT
        assert session.get(Job, load_incidents()[0].job.id).status == "pending"
    result = process(engine, identity, attempt_id)
    assert result.state == RecoveryState.RECOVERED and result.verification["passed"] is True
    report = result.final_report
    assert report["final_status"] == "RECOVERED"
    assert report["initial_diagnosis"] and report["original_failure"]["error_code"] == "STALE_WORKSPACE_LOCK"
    assert report["runbook"] == {"id": "stale-workspace-lock", "version": 1}
    assert report["recovery_history"][0]["attempt_id"] == str(attempt_id)
    assert report["authorization"]["decision"] == "AUTHORIZED"
    assert report["verified_outcome"]["checks"] == {
        "scheduler_succeeded": True, "record_count_matches": True, "checksum_matches": True}
    assert report["reinvestigation"] is None
    with Session(engine) as session:
        job = session.get(Job, load_incidents()[0].job.id)
        attempt = session.get(RecoveryAttempt, attempt_id)
        before = (deepcopy(job.logs), job.updated_at, attempt.completed_at, deepcopy(attempt.verification_results))
        assert job.status == "succeeded" and attempt.outcome == RecoveryOutcome.SUCCEEDED
        assert attempt.completed_at is not None
    repeat = process(engine, identity, attempt_id)
    assert repeat.repeated and repeat.final_report == report and repeat.verification == result.verification
    with Session(engine) as session:
        job, attempt = session.get(Job, load_incidents()[0].job.id), session.get(RecoveryAttempt, attempt_id)
        assert (job.logs, job.updated_at, attempt.completed_at, attempt.verification_results) == before
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1


def test_running_stays_awaiting_then_verified_success(engine):
    identity, attempt_id = setup_retry(engine)
    result = process(engine, identity, attempt_id, "running")
    assert result.state == RecoveryState.AWAITING_RETRY_RESULT
    assert result.verification["completed"] is False and result.verification["passed"] is None
    assert result.final_report is None
    with Session(engine) as session:
        assert session.get(Job, load_incidents()[0].job.id).status == "running"
        attempt = session.get(RecoveryAttempt, attempt_id)
        assert attempt.outcome == RecoveryOutcome.PENDING and attempt.completed_at is None
    repeat = process(engine, identity, attempt_id, "running")
    assert repeat.repeated and repeat.verification == result.verification
    assert process(engine, identity, attempt_id).state == RecoveryState.RECOVERED
    with pytest.raises(OutcomeConflict, match="Stale running"):
        process(engine, identity, attempt_id, "running")


def scripted_reinvestigator(tmp_path, captured):
    def run(job_id, context, *, session):
        captured.append(deepcopy(context))
        log_id = context["new_logs"][0]["id"]
        line = len(session.get(Job, job_id).logs)
        result = diagnosis(proposed_action="ESCALATE", runbook_id=None, runbook_version=None,
                           diagnosis="Retry failed with storage unavailable; escalate for manual storage repair.",
                           evidence=[{"kind": "log", "reference": f"log:{line}:{log_id}"}])
        agent = agent_for(tmp_path, [call("get_job_metadata", {}),
                      call("search_job_logs", {"query": "STORAGE_UNAVAILABLE", "limit": 10, "context": 1}),
                      call("search_runbooks_semantic", {"query": "storage unavailable", "top_k": 3}),
                      {"role": "assistant", "content": json.dumps(result)}])
        diagnosis_result, audit = agent.run(job_id, session=session, recovery_context=context)
        assert "automated retry budget is exhausted" in agent.backend.requests[0][0][-1]["content"]
        return {"result": diagnosis_result.model_dump(mode="json"), "audit": audit, "model": "scripted-test"}
    return run


def test_verified_failure_reuses_existing_agent_once_then_escalates(engine, tmp_path):
    identity, attempt_id = setup_retry(engine, 1)
    captured = []
    reinvestigator = scripted_reinvestigator(tmp_path, captured)
    result = process(engine, identity, attempt_id, investigator=reinvestigator)
    assert result.state == RecoveryState.ESCALATED
    assert result.verification["completed"] and result.verification["passed"] is False
    assert len(captured) == 1
    context = captured[0]
    assert context["failed_action"] == "cleanup_workspace_and_retry"
    assert context["authorization"]["authorization"]["decision"] == "AUTHORIZED"
    assert context["verification"]["scheduler_evidence"]["error_code"] == "STORAGE_UNAVAILABLE"
    assert context["new_logs"] and context["automated_retry_budget_remaining"] == 0
    assert result.final_report["reinvestigation"]["status"] == "COMPLETED"
    assert result.final_report["reinvestigation"]["result"]["proposed_action"] == "ESCALATE"
    assert process(engine, identity, attempt_id, investigator=reinvestigator).repeated
    assert len(captured) == 1
    with Session(engine) as session:
        attempt = session.get(RecoveryAttempt, attempt_id)
        investigation = session.get(Investigation, identity)
        assert attempt.outcome == "failed" and attempt.completed_at is not None
        assert investigation.status == "escalated"
        assert [f["state"] for f in investigation.findings if f.get("type") == "recovery_lifecycle"] == [
            "AWAITING_RETRY_RESULT", "RECOVERY_FAILED", "ESCALATED"]
        assert session.get(Job, investigation.job_id).status == "failed"
    with Session(engine) as session:
        assert initiate_recovery(identity, session=session).repeated
    # Even a fresh model proposal in a separate investigation cannot obtain a second attempt.
    with Session(engine) as session:
        other = save_proposal(session, job_id=load_incidents()[1].job.id)
    with Session(engine) as session:
        rejected = initiate_recovery(other, session=session)
        assert rejected.authorization.decision == "REJECTED"
        assert "Maximum one" in rejected.authorization.reason
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1


def test_provider_failure_generates_sanitized_fallback_once(engine):
    identity, attempt_id = setup_retry(engine, 1)
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        return unavailable()

    result = process(engine, identity, attempt_id, investigator=fail)
    assert result.state == RecoveryState.ESCALATED
    assert result.final_report["reinvestigation"]["status"] == "FALLBACK"
    assert "secret" not in json.dumps(result.model_dump(mode="json"))
    assert process(engine, identity, attempt_id, investigator=fail).repeated
    assert calls == [1]


def test_rejected_authorization_escalation_without_job_changes(client, engine):
    identity = client.post("/investigations", json={"job_id": str(load_incidents()[2].job.id)}).json()["id"]
    before = client.get(f"/jobs/{load_incidents()[2].job.id}").json()
    first = client.post(f"/investigations/{identity}/recovery").json()
    report = client.get(f"/investigations/{identity}").json()
    assert first["authorization"]["decision"] == "REJECTED"
    assert report["status"] == "escalated" and report["recovery_state"] == "ESCALATED"
    assert report["final_report"]["authorization"]["reason"]
    assert report["final_report"]["recovery_history"] == []
    assert report["final_report"]["verified_outcome"] is None
    assert report["final_report"]["next_steps"]
    assert client.get(f"/jobs/{load_incidents()[2].job.id}").json() == before
    assert client.post(f"/investigations/{identity}/recovery").json() == first
    assert client.get(f"/investigations/{identity}").json() == report
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0


@pytest.mark.parametrize("mutation", [
    lambda x: x.update(attempt_id=str(uuid4())),
    lambda x: x.update(job_id=str(uuid4())),
    lambda x: x.update(source="llm_claim"),
    lambda x: x.update(source_digest="forged"),
    lambda x: x.update(completed=False),
    lambda x: x.update(exit_code=1),
    lambda x: x.update(output_record_count=99),
    lambda x: x.update(checksum_valid=False),
    lambda x: x.update(input_checksum="wrong-input"),
    lambda x: x.update(observed_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat()),
    lambda x: x.update(observed_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
    lambda x: x.pop("exit_code"),
    lambda x: x.update(output_record_count=True),
])
def test_invalid_simulated_evidence_rolls_back_without_job_changes(engine, monkeypatch, mutation):
    identity, attempt_id = setup_retry(engine)
    from app import outcomes
    original_observe = outcomes.observe_retry

    def corrupt(*args):
        raw = original_observe(*args)
        mutation(raw)
        return raw

    monkeypatch.setattr(outcomes, "observe_retry", corrupt)
    with pytest.raises(OutcomeConflict):
        process(engine, identity, attempt_id)
    with Session(engine) as session:
        attempt = session.get(RecoveryAttempt, attempt_id)
        assert attempt.outcome == "pending" and attempt.verification_results is None
        assert session.get(Job, load_incidents()[0].job.id).status == "pending"
        assert len(session.get(Job, load_incidents()[0].job.id).logs) == 4
        assert session.get(Investigation, identity).final_report is None


@pytest.mark.parametrize("output_change", [
    {"output_record_count": 99}, {"checksum_valid": False}, {"output_checksum": "corrupt-output"},
])
def test_authoritative_output_verification_failure_escalates(engine, monkeypatch, output_change):
    identity, attempt_id = setup_retry(engine)
    from app import simulator
    fixture, digest = retry_fixture(load_incidents()[0].job.id)
    changed = fixture.model_copy(update=output_change)
    monkeypatch.setattr(simulator, "retry_fixture", lambda job_id: (changed, "test-authoritative-output-failure"))
    result = process(engine, identity, attempt_id)
    assert result.state == RecoveryState.ESCALATED
    assert result.verification["scheduler_evidence"]["scheduler_status"] == "succeeded"
    assert result.verification["passed"] is False
    with Session(engine) as session:
        assert session.get(Job, load_incidents()[0].job.id).failure_details["error_code"] == "OUTPUT_VERIFICATION_FAILED"


def test_unknown_attempt_and_cross_investigation_binding(engine):
    identity, attempt_id = setup_retry(engine)
    with pytest.raises(LookupError):
        process(engine, identity, uuid4())
    with pytest.raises(LookupError):
        process(engine, uuid4(), attempt_id)
    with Session(engine) as session:
        other = Investigation(job_id=load_incidents()[0].job.id)
        session.add(other)
        session.commit()
        other_id = other.id
    with pytest.raises(LookupError):
        process(engine, other_id, attempt_id)


def test_outcome_api_and_report_exposure(client, engine):
    with Session(engine) as session:
        identity = save_proposal(session)
    initiated = client.post(f"/investigations/{identity}/recovery").json()
    attempt_id = initiated["attempt_id"]
    assert client.get(f"/investigations/{identity}").json()["recovery_state"] == "AWAITING_RETRY_RESULT"
    response = client.post(f"/investigations/{identity}/outcome", json={"attempt_id": attempt_id, "phase": "completed"})
    assert response.status_code == 200 and response.json()["state"] == "RECOVERED"
    saved = client.get(f"/investigations/{identity}").json()
    assert saved["final_report"] == response.json()["final_report"]
    assert saved["recovery_attempts"][0]["verification_results"]["passed"]
    stale = client.post(f"/investigations/{identity}/outcome", json={"attempt_id": attempt_id, "phase": "running"})
    assert stale.status_code == 409
    assert client.post(f"/investigations/{identity}/outcome", json={"attempt_id": str(uuid4()), "phase": "completed"}).status_code == 404
    assert client.post(f"/investigations/{identity}/outcome", json={"attempt_id": attempt_id, "phase": "completed", "passed": True}).status_code == 422
    assert client.post(f"/investigations/{identity}/outcome", json={"attempt_id": attempt_id, "phase": "invalid"}).status_code == 422


@pytest.mark.parametrize("scenario", [0, 1])
def test_concurrent_completion_one_terminal_result_and_one_agent_call(engine, tmp_path, scenario):
    database = engine
    if engine.dialect.name == "sqlite":
        database = create_engine(f"sqlite:///{tmp_path / 'outcomes.db'}", connect_args={"timeout": 10})
        Base.metadata.create_all(database)
    try:
        identity, attempt_id = setup_retry(database, scenario)
        barrier = Barrier(2)
        calls = []

        def agent(*args, **kwargs):
            calls.append(1)
            return unavailable()

        def run(_):
            barrier.wait(timeout=10)
            return process(database, identity, attempt_id, investigator=agent)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        with Session(database) as session:
            attempt = session.get(RecoveryAttempt, attempt_id)
            investigation = session.get(Investigation, identity)
            assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1
            assert attempt.outcome == ("succeeded" if scenario == 0 else "failed")
            assert len([log for log in session.get(Job, investigation.job_id).logs
                        if log["event"] in {"retry_succeeded", "retry_failed"}]) == 1
            assert investigation.final_report["final_status"] == ("RECOVERED" if scenario == 0 else "ESCALATED")
        assert len(calls) == scenario
    finally:
        if database is not engine:
            database.dispose()


def test_interrupted_reinvestigation_claim_never_reinvoked_and_explicit_fallback(engine):
    identity, attempt_id = setup_retry(engine, 1)
    calls = []

    def crash(*args, **kwargs):
        calls.append(1)
        raise KeyboardInterrupt("simulated process termination")

    with pytest.raises(KeyboardInterrupt):
        process(engine, identity, attempt_id, investigator=crash)
    duplicate = process(engine, identity, attempt_id, investigator=crash)
    assert duplicate.state == RecoveryState.RECOVERY_FAILED and duplicate.repeated
    assert duplicate.final_report is None and calls == [1]
    with Session(engine) as session:
        result = finalize_failed_recovery(identity, attempt_id, session=session)
    assert result.state == RecoveryState.ESCALATED
    assert result.final_report["reinvestigation"]["status"] == "FALLBACK"
    with Session(engine) as session:
        assert finalize_failed_recovery(identity, attempt_id, session=session).repeated


def test_result_persistence_failure_rolls_back_atomically(engine):
    identity, attempt_id = setup_retry(engine)

    def fail(*args):
        raise RuntimeError("database write failed")

    event.listen(RecoveryAttempt, "before_update", fail)
    try:
        with pytest.raises(RuntimeError):
            process(engine, identity, attempt_id)
    finally:
        event.remove(RecoveryAttempt, "before_update", fail)
    with Session(engine) as session:
        assert session.get(RecoveryAttempt, attempt_id).outcome == "pending"
        assert session.get(Investigation, identity).final_report is None
        job = session.get(Job, load_incidents()[0].job.id)
        assert job.status == "pending" and len(job.logs) == 4


def test_inflight_failure_duplicate_observes_failed_state_without_provider_repeat(engine, tmp_path):
    database = engine
    if engine.dialect.name == "sqlite":
        database = create_engine(f"sqlite:///{tmp_path / 'inflight.db'}", connect_args={"timeout": 10})
        Base.metadata.create_all(database)
    started, release = Event(), Event()
    calls = []
    try:
        identity, attempt_id = setup_retry(database, 1)

        def blocking_agent(*args, **kwargs):
            calls.append(1)
            started.set()
            assert release.wait(timeout=15)
            return unavailable()

        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(process, database, identity, attempt_id, investigator=blocking_agent)
            try:
                assert started.wait(timeout=15)
                duplicate = process(database, identity, attempt_id, investigator=blocking_agent)
                assert duplicate.state == RecoveryState.RECOVERY_FAILED and duplicate.repeated
                assert duplicate.final_report is None
                with Session(database) as session:
                    assert session.get(RecoveryAttempt, attempt_id).outcome == "failed"
                    assert session.get(Investigation, identity).recovery_state == RecoveryState.RECOVERY_FAILED
            finally:
                release.set()
            assert owner.result(timeout=15).state == RecoveryState.ESCALATED
        assert calls == [1]
    finally:
        if database is not engine:
            database.dispose()


@pytest.mark.parametrize("phase", [None, "running", "completed"])
def test_changed_database_job_evidence_rejects_without_overwriting(engine, phase):
    identity, attempt_id = setup_retry(engine)
    if phase:
        process(engine, identity, attempt_id, phase)
    with Session(engine) as session:
        job = session.get(Job, load_incidents()[0].job.id)
        logs = deepcopy(job.logs)
        logs[0]["details"]["record_count"] = 999
        job.logs = logs
        session.commit()
    with pytest.raises(OutcomeConflict, match="changed|Unexpected"):
        process(engine, identity, attempt_id)
    with Session(engine) as session:
        assert session.get(Job, load_incidents()[0].job.id).logs[0]["details"]["record_count"] == 999


def test_malformed_source_fixture_rejected_without_changes(engine, monkeypatch):
    identity, attempt_id = setup_retry(engine)
    from app import simulator
    monkeypatch.setattr(simulator, "_retry_fixture", lambda job_id: (_ for _ in ()).throw(ValueError("secret bad source")))
    with pytest.raises(OutcomeConflict, match="Invalid or unavailable") as error:
        process(engine, identity, attempt_id)
    assert "secret" not in str(error.value)
    with Session(engine) as session:
        assert session.get(RecoveryAttempt, attempt_id).verification_results is None


def test_terminal_source_revision_conflict(engine, monkeypatch):
    identity, attempt_id = setup_retry(engine)
    process(engine, identity, attempt_id)
    from app import simulator
    fixture, digest = retry_fixture(load_incidents()[0].job.id)
    monkeypatch.setattr(simulator, "retry_fixture", lambda job_id: (fixture, "changed-source"))
    with pytest.raises(OutcomeConflict, match="changed source"):
        process(engine, identity, attempt_id)


def test_llm_retry_suggestion_never_triggers_additional_execution(engine):
    identity, attempt_id = setup_retry(engine, 1)

    def suggest_retry(*args, **kwargs):
        return {"result": diagnosis(), "model": "mocked-prohibited-retry-suggestion"}

    result = process(engine, identity, attempt_id, investigator=suggest_retry)
    assert result.state == RecoveryState.ESCALATED
    assert result.final_report["reinvestigation"]["result"]["proposed_action"] == "cleanup_workspace_and_retry"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 1
        assert session.get(Job, load_incidents()[1].job.id).status == "failed"


def test_explicit_finalize_requires_verified_failed_recovery(client, engine):
    with Session(engine) as session:
        identity = save_proposal(session)
    attempt_id = client.post(f"/investigations/{identity}/recovery").json()["attempt_id"]
    assert client.post(f"/investigations/{identity}/recovery/{attempt_id}/finalize").status_code == 409
    assert client.post(f"/investigations/{identity}/recovery/{uuid4()}/finalize").status_code == 404


def test_malformed_proposal_rejection_still_has_final_report(client, engine):
    with Session(engine) as session:
        identity = save_proposal(session)
        investigation = session.get(Investigation, identity)
        findings = deepcopy(investigation.findings)
        findings[0]["result"] = ["invalid"]
        investigation.findings = findings
        session.commit()
    response = client.post(f"/investigations/{identity}/recovery")
    assert response.status_code == 200 and response.json()["authorization"]["decision"] == "REJECTED"
    assert client.get(f"/investigations/{identity}").json()["final_report"]["final_status"] == "ESCALATED"


def test_scenario_c_runbook_prohibits_execution_and_report_preserves_reference(client, engine):
    from app.rag import runbook_sections

    with Session(engine) as session:
        identity = save_proposal(session, job_id=load_incidents()[2].job.id)
        investigation = session.get(Investigation, identity)
        findings = deepcopy(investigation.findings)
        section = next(s for s in runbook_sections() if s.reference == "invalid-input@1:overview")
        findings[0]["result"].update(proposed_action="ESCALATE", runbook_id="invalid-input", runbook_version=1,
                                    diagnosis="Input schema invalid; the runbook prohibits recovery.",
                                    evidence=[{"kind": "runbook", "reference": section.reference}])
        findings[0]["evidence_sources"] = [{"kind": "runbook", "reference": section.reference,
                                          **section.model_dump()}]
        investigation.findings = findings
        session.commit()
    before = client.get(f"/jobs/{load_incidents()[2].job.id}").json()
    response = client.post(f"/investigations/{identity}/recovery").json()
    assert response["authorization"]["decision"] == "REJECTED" and not response["initiated"]
    assert "explicitly permit" in response["authorization"]["reason"]
    saved = client.get(f"/investigations/{identity}").json()
    assert saved["recovery_state"] == "ESCALATED"
    assert saved["final_report"]["runbook"] == {"id": "invalid-input", "version": 1}
    assert saved["recovery_attempts"] == []
    assert client.get(f"/jobs/{load_incidents()[2].job.id}").json() == before


def test_task3_pending_attempt_works_without_migration(engine):
    identity, attempt_id = setup_retry(engine)
    with Session(engine) as session:
        investigation = session.get(Investigation, identity)
        investigation.findings = [f for f in investigation.findings if f.get("type") != "recovery_lifecycle"]
        session.commit()
        assert investigation.recovery_state == RecoveryState.AWAITING_RETRY_RESULT
    assert process(engine, identity, attempt_id).state == RecoveryState.RECOVERED


@pytest.mark.parametrize("status", ["escalated", "recovered"])
def test_historical_closed_report_is_preserved_without_reexecution(engine, status):
    with Session(engine) as session:
        seed_incidents(session)
        session.commit()
        identity = save_proposal(session)
        investigation = session.get(Investigation, identity)
        investigation.status = status
        investigation.final_report = {"summary": "Historical report from an earlier task"}
        session.commit()
    with Session(engine) as session:
        result = initiate_recovery(identity, session=session)
    assert result.authorization.decision == "REJECTED" and not result.initiated
    with Session(engine) as session:
        assert session.get(Investigation, identity).final_report == {"summary": "Historical report from an earlier task"}
        assert session.get(Job, load_incidents()[0].job.id).status == "failed"
        assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0
