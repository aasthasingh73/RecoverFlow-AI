"""Fail-closed policy evaluation. Model prose and retrieval scores are never facts."""
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.catalog import LogEntry, load_runbooks
from app.investigator import Diagnosis
from app.models import Investigation, Job, JobStatus, RecoveryAttempt
from app.rag import runbook_sections
from app.tools import get_job_metadata


class PolicyDecision(BaseModel):
    decision: Literal["AUTHORIZED", "REJECTED"]
    reason: str
    evidence: dict[str, Any]


def validate_policy(investigation: Investigation, job: Job, *, session: Session) -> PolicyDecision:
    """Read authoritative state; caller must hold the job lock until attempt creation.

    Freshness is relative to the saved job snapshot and failure episode, not a
    wall-clock TTL: synthetic fixture timestamps intentionally predate ingestion.
    """
    evidence: dict[str, Any] = {"job_id": str(job.id), "job_status": job.status.value}

    def reject(reason):
        return PolicyDecision(decision="REJECTED", reason=reason, evidence=evidence)

    try:
        if investigation.job_id != job.id:
            return reject("Investigation does not belong to this job")
        diagnoses = [f for f in investigation.findings if f.get("type") == "preliminary_llm_diagnosis"]
        if not diagnoses:
            return reject("Missing investigation proposal and verified evidence")
        finding = diagnoses[-1]
        proposal = Diagnosis.model_validate(finding["result"])
        evidence["proposal"] = proposal.model_dump(mode="json")
        books = [b for b in load_runbooks() if b.id == proposal.runbook_id and b.version == proposal.runbook_version]
        if len(books) != 1:
            return reject("Missing, unknown or ambiguous exact runbook ID/version")
        book = books[0]
        actions = [a for a in book.authorized_actions if a.id == proposal.proposed_action]
        if len(actions) != 1:
            return reject("Runbook does not explicitly permit this action")
        action = actions[0]
        if (action.id != "cleanup_workspace_and_retry" or action.scope != "synthetic_job_workspace_only"
                or action.steps != ["remove_stale_workspace_lock", "retry_job_once"] or action.max_attempts != 1):
            return reject("Unsupported execution plan or scope")
        evidence["runbook"] = book.model_dump(mode="json")
        current = get_job_metadata(job.id, session=session)
        evidence["job_snapshot"] = deepcopy(current)
        sources = finding["evidence_sources"]
        ledger = {s["reference"]: s for s in sources}
        if len(ledger) != len(sources):
            return reject("Ambiguous evidence references")
        for key in ("id", "status", "updated_at", "failure_details"):
            source = ledger.get(f"metadata:{key}", {})
            if source.get("kind") != "metadata" or source.get("value") != current[key]:
                return reject("Missing or stale authoritative job snapshot")
        sections = {s.reference: s for s in runbook_sections()}
        for source in sources:
            if source["kind"] == "metadata":
                key = source["reference"].removeprefix("metadata:")
                if key not in current or source["value"] != current[key]:
                    return reject("Stale or contradictory metadata evidence")
            elif source["kind"] == "log":
                line = source["line"]
                if type(line) is not int or line < 1 or line > len(job.logs) or job.logs[line - 1] != source["entry"]:
                    return reject("Stale log evidence")
            elif source["kind"] == "runbook":
                section = sections.get(source["reference"])
                if section is None or section.text != source["text"]:
                    return reject("Stale runbook evidence")
            else:
                return reject("Unknown evidence source")
        for citation in proposal.evidence:
            if ledger.get(citation.reference, {}).get("kind") != citation.kind:
                return reject("Unverified proposal citation")
        if not any(c.kind == "runbook" and ledger[c.reference].get("runbook_id") == book.id
                   and ledger[c.reference].get("version") == book.version for c in proposal.evidence):
            return reject("Missing exact runbook citation")
        count = session.scalar(select(func.count()).select_from(RecoveryAttempt).join(Investigation)
                               .where(Investigation.job_id == job.id))
        evidence["recovery_attempt_count"] = {"value": count, "source": "database_all_job_investigations"}
        if type(count) is not int or count < 0:
            return reject("Unverified recovery attempt count")
        if count != 0:
            return reject("Maximum one automated retry per job exceeded")
        if job.status != JobStatus.FAILED:
            return reject("Current job status must be failed")
        details = job.failure_details or {}
        if details.get("error_code") not in book.error_codes:
            return reject("Current error code does not match the runbook")
        facts = {"job.status": job.status.value, "recovery_attempt_count": count,
                 **{f"job.failure_details.{key}": value for key, value in details.items()}}
        checked = []
        evidence["preconditions"] = checked
        for condition in action.preconditions:
            actual = facts.get(condition.field)
            checked.append({"field": condition.field, "expected": condition.equals, "value": actual})
            if type(actual) is not type(condition.equals) or actual != condition.equals:
                return reject(f"Missing or failed precondition: {condition.field}")
        # Obtain log proof independently even if the LLM's literal search was empty.
        logs = [LogEntry.model_validate(entry) for entry in job.logs]
        ids = [entry.id for entry in logs]
        if len(ids) != len(set(ids)):
            return reject("Ambiguous duplicate log IDs")
        # A conflicting structured assertion cannot be overridden by a favorable log.
        for entry in logs:
            for key in ("stale_lock_confirmed", "active_worker_count", "input_validated", "synthetic"):
                if key in entry.details and (type(entry.details[key]) is not type(details.get(key))
                                             or entry.details[key] != details.get(key)):
                    return reject(f"Contradictory authoritative log evidence: {key}")
        times = [entry.timestamp for entry in logs]
        if times != sorted(times) or any(t > datetime.now(timezone.utc) for t in times):
            return reject("Ambiguous or future log chronology")
        required = {"input_validated": {"record_count": details.get("input_record_count")},
                    "workspace_inspected": {"stale_lock_confirmed": True, "active_worker_count": 0},
                    "job_failed": {"error_code": "STALE_WORKSPACE_LOCK"}}
        proof = {}
        positions = {}
        for event, expected in required.items():
            matches = [(i, entry) for i, entry in enumerate(logs) if entry.event == event]
            if len(matches) != 1:
                return reject(f"Missing or ambiguous authoritative log evidence: {event}")
            position, entry = matches[0]
            for key, value in expected.items():
                if value is None or type(entry.details.get(key)) is not type(value) or entry.details.get(key) != value:
                    return reject(f"Contradictory authoritative log evidence: {event}")
            proof[event] = entry.model_dump(mode="json")
            positions[event] = position
        if not positions["input_validated"] < positions["workspace_inspected"] < positions["job_failed"] == len(logs) - 1:
            return reject("Log evidence is stale for the current failure episode")
        referenced = details.get("evidence_log_ids")
        if (not isinstance(referenced, list) or not referenced or len(referenced) != len(set(referenced))
                or not set(referenced) <= set(ids)
                or not {proof[e]["id"] for e in ("workspace_inspected", "job_failed")} <= set(referenced)):
            return reject("Missing or unverified failure log references")
        if any(entry.event in {"input_validation_failed", "job_started", "retry_initiated", "workspace_cleaned"}
               for entry in logs):
            return reject("Contradictory or ambiguous failure episode")
        evidence["authoritative_logs"] = proof
        evidence["log_source"] = "database_job_logs_independently_retrieved"
        return PolicyDecision(decision="AUTHORIZED", reason="Exact runbook and all authoritative preconditions verified", evidence=evidence)
    except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
        return reject("Missing, malformed or unverified proposal/evidence")
