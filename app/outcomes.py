"""Explicit outcome processing, durable at-most-once reinvestigation and reports."""
from copy import deepcopy
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.catalog import load_supported_jobs
from app.investigator import Diagnosis
from app.models import Investigation, InvestigationStatus, Job, JobStatus, RecoveryAttempt, RecoveryOutcome, RecoveryState
from app.reinvestigation import reinvestigate
from app.reporting import final_report, record_state
from app.simulator import OutcomeConflict, observe_retry, verify_observation


class OutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    phase: Literal["running", "completed"]


class OutcomeResult(BaseModel):
    investigation_id: UUID
    attempt_id: UUID
    state: RecoveryState
    verification: dict | None
    repeated: bool = False
    final_report: dict | None = None


def _fresh(session):
    if session.in_transaction() or session.new or session.dirty or session.deleted:
        raise ValueError("Outcome processing requires a fresh dedicated session")


def _lock(session, investigation_id, attempt_id):
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    investigation = session.scalar(select(Investigation).where(Investigation.id == investigation_id)
                                   .with_for_update().execution_options(populate_existing=True))
    if investigation is None:
        raise LookupError("Investigation not found")
    job = session.scalar(select(Job).where(Job.id == investigation.job_id).with_for_update()
                         .execution_options(populate_existing=True))
    attempt = session.scalar(select(RecoveryAttempt).where(RecoveryAttempt.id == attempt_id,
                             RecoveryAttempt.investigation_id == investigation.id).with_for_update()
                             .execution_options(populate_existing=True))
    if attempt is None:
        raise LookupError("Recovery attempt not found for this investigation")
    return investigation, job, attempt


def _response(investigation, attempt, repeated=False):
    return OutcomeResult(investigation_id=investigation.id, attempt_id=attempt.id,
                         state=investigation.recovery_state, verification=attempt.verification_results,
                         repeated=repeated, final_report=investigation.final_report)


def _assert_verified_job_state(attempt, job):
    previous = attempt.verification_results or {}
    if (previous.get("job_logs") != job.logs or
            previous.get("job_state_after") != {"status": job.status.value, "failure_details": job.failure_details}):
        raise OutcomeConflict("Job evidence changed after the last scheduler observation")


def _finish(investigation, job, attempt, result):
    investigation.findings = [*investigation.findings, {"type": "reinvestigation_result", **result}]
    investigation.status = InvestigationStatus.ESCALATED
    record_state(investigation, RecoveryState.ESCALATED, attempt_id=str(attempt.id))
    investigation.final_report = final_report(investigation, job, [attempt], state=RecoveryState.ESCALATED,
                                               authorization=attempt.authorization_evidence["authorization"],
                                               reinvestigation=result)


def process_outcome(investigation_id: UUID, request: OutcomeRequest, *, session: Session,
                    investigator=reinvestigate) -> OutcomeResult:
    """No result assertions accepted from callers. An explicit command advances the simulator.

    Failure verification and a durable invocation claim commit before the external
    agent call. Duplicates observe RECOVERY_FAILED while the owner finishes; they
    never invoke the provider. No database write lock is held during provider work.
    """
    _fresh(session)
    context = None
    with session.begin():
        investigation, job, attempt = _lock(session, investigation_id, request.attempt_id)
        previous = attempt.verification_results
        if previous:
            _assert_verified_job_state(attempt, job)
        if attempt.outcome != RecoveryOutcome.PENDING and request.phase != "completed":
            raise OutcomeConflict("Stale running result after terminal completion")
        observation = observe_retry(attempt, job, request.phase)
        verification = verify_observation(attempt, job, observation, request.phase)
        if attempt.outcome != RecoveryOutcome.PENDING:
            if previous is None or previous["scheduler_evidence"]["source_digest"] != observation["source_digest"]:
                raise OutcomeConflict("Terminal result conflicts with persisted verification")
            return _response(investigation, attempt, repeated=True)
        expected_status = JobStatus.RUNNING if previous else JobStatus.PENDING
        snapshot = attempt.authorization_evidence["authorization"]["evidence"]["job_snapshot"]
        if job.status != expected_status or job.failure_details != snapshot["failure_details"]:
            raise OutcomeConflict("Current job state contradicts the pending retry")
        initiation = [entry for entry in job.logs if entry.get("event") == "retry_initiated"
                      and entry.get("details", {}).get("attempt_id") == str(attempt.id)]
        if len(initiation) != 1:
            raise OutcomeConflict("Missing or ambiguous retry initiation evidence")
        if not previous:
            original = next((fixture for fixture in load_supported_jobs() if fixture.id == job.id), None)
            original_logs = [entry.model_dump(mode="json") for entry in original.logs] if original else []
            if job.logs != [*original_logs, initiation[0]]:
                raise OutcomeConflict("Unexpected or changed job evidence after retry initiation")
        if previous and request.phase == "running":
            return _response(investigation, attempt, repeated=True)
        now = datetime.now(timezone.utc)
        completed = verification["completed"]
        passed = verification["passed"]
        event = "retry_running" if not completed else ("retry_succeeded" if passed else "retry_failed")
        new_log = {"id": str(observation["event_id"]), "timestamp": observation["observed_at"],
                   "level": "ERROR" if completed and not passed else "INFO", "event": event,
                   "message": f"Authoritative local simulated scheduler: {event}.", "details": observation}
        job.logs = [*job.logs, new_log]
        verification["job_logs"] = deepcopy(job.logs)
        attempt.verification_results = verification
        if not completed:
            job.status = JobStatus.RUNNING
            verification["job_state_after"] = {"status": job.status.value, "failure_details": deepcopy(job.failure_details)}
            record_state(investigation, RecoveryState.AWAITING_RETRY_RESULT, attempt_id=str(attempt.id))
            return _response(investigation, attempt)
        attempt.completed_at = datetime.fromisoformat(observation["observed_at"])
        attempt.outcome = RecoveryOutcome.SUCCEEDED if passed else RecoveryOutcome.FAILED
        attempt.outcome_details = "Simulated retry independently verified successful." if passed else "Simulated recovery definitively failed scheduler or output verification."
        job.status = JobStatus.SUCCEEDED if passed else JobStatus.FAILED
        if passed:
            verification["job_state_after"] = {"status": job.status.value, "failure_details": deepcopy(job.failure_details)}
            investigation.status = InvestigationStatus.RECOVERED
            record_state(investigation, RecoveryState.RECOVERED, attempt_id=str(attempt.id))
            investigation.final_report = final_report(investigation, job, [attempt], state=RecoveryState.RECOVERED,
                                                       authorization=attempt.authorization_evidence["authorization"])
            return _response(investigation, attempt)
        job.failure_details = {**snapshot["failure_details"],
                               "error_code": observation["error_code"] or "OUTPUT_VERIFICATION_FAILED",
                               "message": attempt.outcome_details, "recovery_attempt_id": str(attempt.id),
                               "evidence_log_ids": [new_log["id"]]}
        verification["job_state_after"] = {"status": job.status.value, "failure_details": deepcopy(job.failure_details)}
        record_state(investigation, RecoveryState.RECOVERY_FAILED, attempt_id=str(attempt.id))
        investigation.status = InvestigationStatus.INVESTIGATING
        context = {"investigation_id": str(investigation.id), "job_id": str(job.id),
                   "attempt_id": str(attempt.id), "original_findings": deepcopy(investigation.findings),
                   "failed_action": attempt.approved_action, "authorization": deepcopy(attempt.authorization_evidence),
                   "verification": deepcopy(verification), "new_logs": [new_log],
                   "automated_retry_budget_remaining": 0}
        investigation.findings = [*investigation.findings, {"type": "reinvestigation_claim",
                                    "attempt_id": str(attempt.id), "claimed_at": now.isoformat()}]
    # Commit above makes the at-most-once claim visible before model initialization.
    try:
        with session.begin():
            result = investigator(job.id, context, session=session)
            # A model diagnosis is supplemental and never controls lifecycle or retry count.
            diagnosis = Diagnosis.model_validate(result["result"])
            result = {**result, "result": diagnosis.model_dump(mode="json"), "status": "COMPLETED",
                      "attempt_id": str(request.attempt_id), "completed_at": datetime.now(timezone.utc).isoformat()}
    except Exception:
        # Provider/configuration errors may contain credentials or request text.
        result = {"status": "FALLBACK", "reason": "Reinvestigation unavailable or invalid; deterministic escalation.",
                  "attempt_id": str(request.attempt_id), "completed_at": datetime.now(timezone.utc).isoformat()}
    with session.begin():
        investigation, job, attempt = _lock(session, investigation_id, request.attempt_id)
        if investigation.final_report is None:
            _finish(investigation, job, attempt, result)
        return _response(investigation, attempt)


def finalize_failed_recovery(investigation_id: UUID, attempt_id: UUID, *, session: Session) -> OutcomeResult:
    """Explicit crash-recovery fallback; never reclaims or repeats a model invocation."""
    _fresh(session)
    with session.begin():
        investigation, job, attempt = _lock(session, investigation_id, attempt_id)
        if (attempt.outcome != RecoveryOutcome.FAILED or not attempt.verification_results
                or attempt.verification_results.get("completed") is not True
                or attempt.verification_results.get("passed") is not False
                or job.status != JobStatus.FAILED):
            raise OutcomeConflict("Only a verified failed recovery may be finalized")
        _assert_verified_job_state(attempt, job)
        if investigation.final_report is not None:
            return _response(investigation, attempt, repeated=True)
        _finish(investigation, job, attempt, {"status": "FALLBACK", "attempt_id": str(attempt.id),
                  "completed_at": datetime.now(timezone.utc).isoformat(),
                  "reason": "Explicit deterministic finalization of interrupted reinvestigation; no provider retry."})
        return _response(investigation, attempt)
