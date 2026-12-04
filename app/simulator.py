"""Versioned local scheduler evidence. Request bodies never supply result facts."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.resources import files
import json
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.catalog import load_supported_jobs
from app.models import Job, RecoveryAttempt


class OutcomeConflict(ValueError):
    """Invalid, contradictory or stale simulated evidence; safe for API display."""


class RetryFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    version: int = Field(ge=1)
    job_id: UUID
    scheduler_status: Literal["succeeded", "failed"]
    exit_code: int = Field(ge=0)
    input_record_count: int = Field(ge=0)
    output_record_count: int | None = Field(ge=0)
    input_checksum: str = Field(min_length=1)
    output_checksum: str | None
    checksum_valid: bool
    error_code: str | None


class SchedulerObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Literal["local_simulator_v1"]
    source_id: str
    source_version: int
    source_digest: str
    event_id: UUID
    job_id: UUID
    attempt_id: UUID
    observed_at: AwareDatetime
    scheduler_status: Literal["running", "succeeded", "failed"]
    completed: bool
    exit_code: int | None
    input_record_count: int
    output_record_count: int | None
    input_checksum: str
    output_checksum: str | None
    checksum_valid: bool | None
    error_code: str | None


def _retry_fixture(job_id: UUID) -> tuple[RetryFixture, str]:
    candidates = [RetryFixture.model_validate_json(p.read_text())
                  for p in sorted(files("app").joinpath("data", "retry_results").iterdir(), key=lambda p: p.name)
                  if p.name.endswith(".json")]
    matches = [f for f in candidates if f.job_id == job_id]
    if len(matches) != 1:
        raise OutcomeConflict("No unique authoritative simulated result for this job")
    fixture = matches[0]
    digest = sha256(fixture.model_dump_json().encode()).hexdigest()
    if ((fixture.scheduler_status == "succeeded" and (fixture.exit_code != 0 or fixture.error_code is not None))
            or (fixture.scheduler_status == "failed" and (fixture.exit_code == 0 or not fixture.error_code))):
        raise OutcomeConflict("Contradictory simulated scheduler completion evidence")
    return fixture, digest


def retry_fixture(job_id: UUID) -> tuple[RetryFixture, str]:
    try:
        return _retry_fixture(job_id)
    except OutcomeConflict:
        raise
    except (OSError, ValueError, TypeError):
        raise OutcomeConflict("Invalid or unavailable authoritative simulator fixture") from None


def observe_retry(attempt: RecoveryAttempt, job: Job, phase: Literal["running", "completed"]) -> dict:
    fixture, digest = retry_fixture(job.id)
    terminal = phase == "completed"
    return {
        "source": "local_simulator_v1", "source_id": fixture.id, "source_version": fixture.version,
        "source_digest": digest, "event_id": str(uuid5(attempt.id, phase)),
        "job_id": str(job.id), "attempt_id": str(attempt.id),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "scheduler_status": fixture.scheduler_status if terminal else "running", "completed": terminal,
        "exit_code": fixture.exit_code if terminal else None,
        "input_record_count": fixture.input_record_count, "input_checksum": fixture.input_checksum,
        "output_record_count": fixture.output_record_count if terminal else None,
        "output_checksum": fixture.output_checksum if terminal else None,
        "checksum_valid": fixture.checksum_valid if terminal else None,
        "error_code": fixture.error_code if terminal else None,
    }


def verify_observation(attempt: RecoveryAttempt, job: Job, raw: dict, phase: str) -> dict:
    """Recheck source, identity, chronology, completion and output predicates."""
    try:
        observation = SchedulerObservation.model_validate_json(json.dumps(raw))
        fixture, digest = retry_fixture(job.id)
        audit = attempt.authorization_evidence
        snapshot = audit["authorization"]["evidence"]["job_snapshot"]
        incidents = [fixture for fixture in load_supported_jobs() if fixture.id == job.id]
        if len(incidents) != 1:
            raise OutcomeConflict("Unknown simulation job")
        original = incidents[0]
        if (snapshot["failure_details"] != original.failure_details or snapshot["name"] != original.name
                or snapshot["id"] != str(job.id) or audit["executor"] != "deterministic_simulation_v1"
                or audit["authorization"]["decision"] != "AUTHORIZED"
                or attempt.approved_action != "cleanup_workspace_and_retry"):
            raise OutcomeConflict("Simulated result does not match the authorized job snapshot")
        # Do not trust the observer: independently derive facts from the catalog below.
        terminal = phase == "completed"
        facts = {"source": "local_simulator_v1", "source_id": fixture.id, "source_version": fixture.version,
                 "source_digest": digest, "event_id": str(uuid5(attempt.id, phase)),
                 "job_id": str(job.id), "attempt_id": str(attempt.id),
                 "scheduler_status": fixture.scheduler_status if terminal else "running", "completed": terminal,
                 "exit_code": fixture.exit_code if terminal else None,
                 "input_record_count": fixture.input_record_count, "input_checksum": fixture.input_checksum,
                 "output_record_count": fixture.output_record_count if terminal else None,
                 "output_checksum": fixture.output_checksum if terminal else None,
                 "checksum_valid": fixture.checksum_valid if terminal else None,
                 "error_code": fixture.error_code if terminal else None}
        normalized = observation.model_dump(mode="json")
        if any(normalized[key] != value for key, value in facts.items()):
            raise OutcomeConflict("Contradictory or incorrectly bound scheduler evidence")
        authorized_at = datetime.fromisoformat(audit["authorized_at"])
        if observation.observed_at < authorized_at or observation.observed_at > datetime.now(timezone.utc):
            raise OutcomeConflict("Stale or future scheduler evidence")
        previous = (attempt.verification_results or {}).get("scheduler_evidence")
        if previous and (previous["source_digest"] != digest
                         or observation.observed_at < datetime.fromisoformat(previous["observed_at"])):
            raise OutcomeConflict("Stale scheduler observation or changed source")
        if fixture.input_record_count != snapshot["failure_details"]["input_record_count"]:
            raise OutcomeConflict("Input evidence does not match the authorized snapshot")
        passed = (terminal and observation.scheduler_status == "succeeded" and observation.exit_code == 0
                  and observation.output_record_count == observation.input_record_count
                  and observation.checksum_valid is True
                  and observation.output_checksum == observation.input_checksum)
        return {"verified_at": datetime.now(timezone.utc).isoformat(), "completed": terminal,
                "passed": passed if terminal else None, "scheduler_evidence": normalized,
                "checks": {"scheduler_succeeded": observation.scheduler_status == "succeeded",
                           "record_count_matches": observation.output_record_count == observation.input_record_count,
                           "checksum_matches": observation.checksum_valid is True and
                                               observation.output_checksum == observation.input_checksum}}
    except OutcomeConflict:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise OutcomeConflict("Invalid or missing authoritative simulated evidence") from None


class SimulationSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Literal["local_simulator_schedule_v1"]
    attempt_id: UUID
    initiated_at: AwareDatetime
    ready_at: AwareDatetime | None


def simulation_schedule(attempt_id: UUID, authorized_at: str, *, job_id: UUID | None = None) -> dict:
    """Persist availability once; elapsed time never determines the outcome facts."""
    from app.config import SimulatorSettings

    settings = SimulatorSettings()
    initiated = datetime.fromisoformat(authorized_at)
    held_demo = job_id == UUID("00000000-0000-4000-8000-000000000005")
    ready = initiated + timedelta(seconds=settings.completion_delay_seconds) if settings.auto_complete and not held_demo else None
    return SimulationSchedule(source="local_simulator_schedule_v1", attempt_id=attempt_id,
                              initiated_at=initiated, ready_at=ready).model_dump(mode="json")


def available_phase(attempt: RecoveryAttempt, now: datetime) -> Literal["running", "completed"]:
    """Release an already-defined fixture result; unknown/legacy availability stays running."""
    raw = attempt.authorization_evidence.get("simulation_schedule")
    if raw is None:
        return "running"
    try:
        schedule = SimulationSchedule.model_validate_json(json.dumps(raw))
        authorized = datetime.fromisoformat(attempt.authorization_evidence["authorized_at"])
        if (schedule.attempt_id != attempt.id or schedule.initiated_at != authorized
                or (schedule.ready_at is not None and schedule.ready_at < authorized)):
            raise OutcomeConflict("Invalid simulated availability binding or chronology")
        return "completed" if schedule.ready_at is not None and now >= schedule.ready_at else "running"
    except OutcomeConflict:
        raise
    except (ValueError, TypeError, KeyError):
        raise OutcomeConflict("Invalid simulated availability schedule") from None
