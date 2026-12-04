from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models import InvestigationStatus, JobStatus, RecoveryOutcome, RecoveryState


class InvestigationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: UUID


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    status: JobStatus
    failure_details: dict[str, Any] | None
    logs: list[dict[str, Any]]
    created_at: datetime
    updated_at: datetime


class RecoveryAttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    investigation_id: UUID
    approved_action: str
    runbook_id: str
    runbook_version: int
    authorization_evidence: dict[str, Any]
    outcome: RecoveryOutcome
    outcome_details: str | None
    verification_results: dict[str, Any] | None
    created_at: datetime
    completed_at: datetime | None


class InvestigationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    job_id: UUID
    status: InvestigationStatus
    recovery_state: RecoveryState | None
    findings: list[dict[str, Any]]
    final_report: dict[str, Any] | None
    recovery_attempts: list[RecoveryAttemptRead]
    created_at: datetime
    updated_at: datetime
