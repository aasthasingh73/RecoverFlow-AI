"""Deterministic reports; model findings are supplementary, never outcome evidence."""
from datetime import datetime, timezone

from app.models import Investigation, Job, RecoveryAttempt, RecoveryState


def record_state(investigation: Investigation, state: RecoveryState, **details) -> None:
    investigation.findings = [*investigation.findings, {
        "type": "recovery_lifecycle", "state": state.value,
        "recorded_at": datetime.now(timezone.utc).isoformat(), **details,
    }]


def final_report(investigation: Investigation, job: Job, attempts: list[RecoveryAttempt], *,
                 state: RecoveryState, authorization: dict, reinvestigation: dict | None = None) -> dict:
    diagnoses = [f for f in investigation.findings if f.get("type") == "preliminary_llm_diagnosis"]
    diagnosis = diagnoses[0].get("result") if diagnoses else None
    proposal = authorization.get("evidence", {}).get("proposal") or (diagnoses[-1].get("result", {}) if diagnoses else {})
    if not isinstance(proposal, dict):
        proposal = {}
    original = (attempts[0].authorization_evidence.get("authorization", {}).get("evidence", {})
                .get("job_snapshot", {}).get("failure_details") if attempts else job.failure_details)
    return {
        "report_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
        "job_id": str(job.id), "investigation_id": str(investigation.id),
        "initial_diagnosis": diagnosis, "original_failure": original,
        "proposed_action": proposal.get("proposed_action"),
        "runbook": {"id": proposal.get("runbook_id"), "version": proposal.get("runbook_version")},
        "authorization": authorization,
        "recovery_history": [{"attempt_id": str(a.id), "action": a.approved_action,
                              "runbook_id": a.runbook_id, "runbook_version": a.runbook_version,
                              "authorization_evidence": a.authorization_evidence,
                              "outcome": a.outcome.value, "verification": a.verification_results,
                              "completed_at": a.completed_at.isoformat() if a.completed_at else None}
                             for a in attempts],
        "verified_outcome": attempts[-1].verification_results if attempts else None,
        "reinvestigation": reinvestigation, "final_status": state.value,
        "next_steps": (["No further automated action required; simulated recovery verified."]
                       if state == RecoveryState.RECOVERED else
                       ["Manual review required; inspect recorded authorization and verification evidence.",
                        "Do not initiate another automated retry for a job with an existing attempt."]),
    }
