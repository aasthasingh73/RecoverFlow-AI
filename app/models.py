from datetime import datetime
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, Enum as SAEnum, ForeignKey, Integer, String, Text, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class InvestigationStatus(str, Enum):
    PENDING = "pending"
    INVESTIGATING = "investigating"
    RECOVERED = "recovered"
    ESCALATED = "escalated"


class RecoveryState(str, Enum):
    AWAITING_RETRY_RESULT = "AWAITING_RETRY_RESULT"
    RECOVERED = "RECOVERED"
    RECOVERY_FAILED = "RECOVERY_FAILED"
    ESCALATED = "ESCALATED"


class RecoveryOutcome(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def enum_type(enum: type[Enum], name: str) -> SAEnum:
    # String values with CHECK constraints work on both PostgreSQL and test SQLite.
    return SAEnum(
        enum, name=name, native_enum=False, create_constraint=True,
        values_callable=lambda members: [member.value for member in members],
    )


JSON_DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[JobStatus] = mapped_column(enum_type(JobStatus, "job_status"), default=JobStatus.PENDING)
    failure_details: Mapped[dict[str, Any] | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    logs: Mapped[list[dict[str, Any]]] = mapped_column(JSON_DOCUMENT, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class Investigation(Base):
    __tablename__ = "investigations"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="RESTRICT"), index=True)
    status: Mapped[InvestigationStatus] = mapped_column(
        enum_type(InvestigationStatus, "investigation_status"), default=InvestigationStatus.PENDING,
    )
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSON_DOCUMENT, default=list)
    final_report: Mapped[dict[str, Any] | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )
    recovery_attempts: Mapped[list["RecoveryAttempt"]] = relationship(
        back_populates="investigation", order_by="RecoveryAttempt.created_at",
    )

    @property
    def recovery_state(self) -> RecoveryState | None:
        for finding in reversed(self.findings):
            if finding.get("type") == "recovery_lifecycle":
                return RecoveryState(finding["state"])
        if self.status == InvestigationStatus.RECOVERED:
            return RecoveryState.RECOVERED
        if self.status == InvestigationStatus.ESCALATED:
            return RecoveryState.ESCALATED
        # Compatibility for already initiated Task 3 attempts, without data migration.
        if any(a.outcome == RecoveryOutcome.PENDING for a in self.recovery_attempts):
            return RecoveryState.AWAITING_RETRY_RESULT
        return None


class RecoveryAttempt(Base):
    __tablename__ = "recovery_attempts"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    investigation_id: Mapped[UUID] = mapped_column(
        ForeignKey("investigations.id", ondelete="RESTRICT"), index=True,
    )
    approved_action: Mapped[str] = mapped_column(String(100))
    runbook_id: Mapped[str] = mapped_column(String(100))
    runbook_version: Mapped[int] = mapped_column(Integer)
    authorization_evidence: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT)
    outcome: Mapped[RecoveryOutcome] = mapped_column(
        enum_type(RecoveryOutcome, "recovery_outcome"), default=RecoveryOutcome.PENDING,
    )
    outcome_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_results: Mapped[dict[str, Any] | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    investigation: Mapped[Investigation] = relationship(back_populates="recovery_attempts")
