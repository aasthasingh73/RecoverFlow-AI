"""Load validated, version-controlled synthetic inputs; never execute runbook actions."""

import json
from importlib.resources import files
from typing import Any, Literal, TypeVar
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.models import Job, JobStatus


class CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LogEntry(CatalogModel):
    id: str
    timestamp: AwareDatetime
    level: Literal["INFO", "WARN", "ERROR"]
    event: str
    message: str
    details: dict[str, Any]


class JobFixture(CatalogModel):
    id: UUID
    name: str
    status: Literal["failed"]
    failure_details: dict[str, Any]
    logs: list[LogEntry] = Field(min_length=1)


class ExpectedResolution(CatalogModel):
    recovery_permitted: bool
    cleanup_succeeds: bool | None
    retry_succeeds: bool | None
    verification_passes: bool | None
    final_status: Literal["recovered", "escalated"]


class IncidentFixture(CatalogModel):
    scenario: Literal["A", "B", "C", "D"]
    description: str
    runbook_id: str
    job: JobFixture
    expected_resolution: ExpectedResolution


class Precondition(CatalogModel):
    # Declarative equality predicates evaluated by app.policy.
    field: str
    equals: str | bool | int


class AuthorizedAction(CatalogModel):
    id: Literal["cleanup_workspace_and_retry"]
    scope: Literal["synthetic_job_workspace_only"]
    max_attempts: Literal[1]
    preconditions: list[Precondition] = Field(min_length=1)
    steps: list[Literal["remove_stale_workspace_lock", "retry_job_once"]] = Field(min_length=1)
    verification: list[str] = Field(min_length=1)
    on_failure: Literal["escalate"]


class Runbook(CatalogModel):
    id: str
    version: int = Field(ge=1)
    title: str
    error_codes: list[str] = Field(min_length=1)
    authorized_actions: list[AuthorizedAction]
    on_unmet_preconditions: Literal["escalate"]
    escalation_reason: str


CatalogItem = TypeVar("CatalogItem", bound=CatalogModel)


def _load_catalog(folder: str, model: type[CatalogItem]) -> list[CatalogItem]:
    directory = files("app").joinpath("data", folder)
    return [
        model.model_validate(json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(directory.iterdir(), key=lambda path: path.name)
        if path.name.endswith(".json")
    ]


def load_incidents() -> list[IncidentFixture]:
    return _load_catalog("incidents", IncidentFixture)


def load_runbooks() -> list[Runbook]:
    return _load_catalog("runbooks", Runbook)


def seed_incidents(session: Session) -> int:
    """Insert missing jobs only; the caller owns the transaction."""
    incidents = load_incidents()
    inserted = 0
    for incident in incidents:
        if session.get(Job, incident.job.id) is None:
            data = incident.job.model_dump(mode="json", exclude={"id", "status"})
            session.add(Job(id=incident.job.id, status=JobStatus.FAILED, **data))
            inserted += 1
    session.flush()
    return inserted


def load_supported_jobs() -> list[JobFixture]:
    """Original incident catalog plus the explicitly seeded running demonstration."""
    return [incident.job for incident in load_incidents()] + _load_catalog("demos", JobFixture)


def seed_demo_jobs(session: Session) -> int:
    inserted = 0
    for fixture in _load_catalog("demos", JobFixture):
        if session.get(Job, fixture.id) is None:
            data = fixture.model_dump(mode="json", exclude={"id", "status"})
            session.add(Job(id=fixture.id, status=JobStatus.FAILED, **data))
            inserted += 1
    session.flush()
    return inserted
