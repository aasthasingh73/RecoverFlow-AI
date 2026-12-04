"""Explicit transactional simulation; no scheduler, filesystem or model tool access."""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import Investigation, Job, JobStatus, RecoveryAttempt, RecoveryOutcome, InvestigationStatus, RecoveryState
from app.policy import PolicyDecision, validate_policy
from app.reporting import final_report, record_state
from app.simulator import simulation_schedule


class RecoveryResult(BaseModel):
    authorization: PolicyDecision
    attempt_id: UUID | None = None
    initiated: bool = False
    repeated: bool = False


def initiate_recovery(investigation_id: UUID, *, session: Session) -> RecoveryResult:
    """Own one transaction in a fresh dedicated session; commit before responding.

    PostgreSQL row locks serialize all investigations for a job. SQLite requires
    BEGIN IMMEDIATE before reads (FOR UPDATE is ignored there). All supported
    execution paths use this boundary; a decision object is never an execution token.
    """
    if session.in_transaction() or session.new or session.dirty or session.deleted:
        raise ValueError("Recovery requires a fresh dedicated session")
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        investigation = session.scalar(select(Investigation).where(Investigation.id == investigation_id)
                                       .with_for_update().execution_options(populate_existing=True))
        if investigation is None:
            raise LookupError("Investigation not found")
        job = session.scalar(select(Job).where(Job.id == investigation.job_id).with_for_update()
                             .execution_options(populate_existing=True))
        previous = session.scalars(select(RecoveryAttempt).where(
            RecoveryAttempt.investigation_id == investigation.id)).all()
        # The investigation ID is the stable request identity; no new token can bypass the job limit.
        for attempt in previous:
            audit = attempt.authorization_evidence
            if audit.get("executor") == "deterministic_simulation_v1":
                return RecoveryResult(authorization=PolicyDecision.model_validate(audit["authorization"]),
                                      attempt_id=attempt.id, initiated=True, repeated=True)
        # Rejection closes this investigation; replay its original decision.
        if investigation.status in {InvestigationStatus.ESCALATED, InvestigationStatus.RECOVERED} and investigation.final_report:
            saved = investigation.final_report.get("authorization", {})
            if saved.get("decision") == "REJECTED":
                return RecoveryResult(authorization=PolicyDecision.model_validate(saved))
            return RecoveryResult(authorization=PolicyDecision(
                decision="REJECTED", reason="Investigation is already closed; existing report preserved",
                evidence={"job_id": str(job.id), "investigation_status": investigation.status.value}))
        decision = validate_policy(investigation, job, session=session)
        now = datetime.now(timezone.utc).isoformat()
        investigation.findings = [*investigation.findings, {"type": "deterministic_policy_decision",
                                    "created_at": now, **decision.model_dump(mode="json")}]
        if decision.decision == "REJECTED":
            investigation.status = InvestigationStatus.ESCALATED
            investigation.final_report = final_report(investigation, job, previous, state=RecoveryState.ESCALATED,
                                                       authorization=decision.model_dump(mode="json"))
            return RecoveryResult(authorization=decision)
        attempt_id = uuid4()
        proposal = decision.evidence["proposal"]
        steps = [{"step": "remove_stale_workspace_lock", "status": "simulated", "scope": "synthetic_job_workspace_only"},
                 {"step": "retry_job_once", "status": "initiated", "simulated": True}]
        session.add(RecoveryAttempt(
            id=attempt_id, investigation_id=investigation.id,
            approved_action=proposal["proposed_action"], runbook_id=proposal["runbook_id"],
            runbook_version=proposal["runbook_version"], outcome=RecoveryOutcome.PENDING,
            authorization_evidence={"executor": "deterministic_simulation_v1", "authorized_at": now,
                                    "authorization": decision.model_dump(mode="json"), "steps": steps,
                                    "simulation_schedule": simulation_schedule(attempt_id, now, job_id=job.id)},
            outcome_details="Simulated cleanup recorded and retry initiated; outcome has not been verified.",
        ))
        job.status = JobStatus.PENDING
        job.logs = [*job.logs, {"id": f"recovery-{attempt_id}", "timestamp": now, "level": "INFO",
                    "event": "retry_initiated", "message": "Simulated workspace cleanup and retry initiated; awaiting verification.",
                    "details": {"attempt_id": str(attempt_id), "simulated": True, "steps": steps}}]
        record_state(investigation, RecoveryState.AWAITING_RETRY_RESULT, attempt_id=str(attempt_id))
        session.flush()
        return RecoveryResult(authorization=decision, attempt_id=attempt_id, initiated=True)
