"""Deterministic evidence retrieval; no policy evaluation or recovery execution.

Callers supply a Session. Reads suppress autoflush and never commit, roll back,
or change ORM entities. Results are detached JSON-compatible dictionaries.
"""

from copy import deepcopy
import json
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.catalog import load_runbooks
from app.models import Job


class JobNotFoundError(LookupError):
    """The requested job does not exist."""


def _job_id(job_id: UUID | str) -> UUID:
    return job_id if isinstance(job_id, UUID) else UUID(job_id)


def get_job_metadata(job_id: UUID | str, *, session: Session) -> dict[str, Any]:
    """Read persisted metadata for any job status without loading its logs.

    No real scheduler metadata exists. Return null explicitly rather than deriving
    scheduler state or deadlines from timestamps or synthetic fixture outcomes.
    """
    identity = _job_id(job_id)
    with session.no_autoflush:
        row = session.execute(select(
            Job.id, Job.name, Job.status, Job.created_at, Job.updated_at,
            Job.failure_details,
        ).where(Job.id == identity)).mappings().one_or_none()
    if row is None:
        raise JobNotFoundError(f"Job {identity} not found")
    return {
        "id": str(row["id"]), "name": row["name"], "status": row["status"].value,
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
        "failure_details": deepcopy(row["failure_details"]),
        "scheduler_metadata": None,
    }


def _bounded_integer(name: str, value: int, lower: int, upper: int) -> None:
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer between {lower} and {upper}")


def search_job_logs(
    job_id: UUID | str, query: str, *, session: Session,
    limit: int = 10, offset: int = 0, context: int = 1,
) -> dict[str, Any]:
    """Literal, case-insensitive search of each structured log's JSON fields.

    Return matching events in stored order with 1-based line references and
    optional event IDs. Each hit has at most `context` entries before/after it;
    these need not match. Pagination counts hits, not context entries. Limits
    bound returned entry counts, not bytes. No regex or query execution occurs.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise ValueError("query must contain 1–500 characters and not be blank")
    _bounded_integer("limit", limit, 1, 50)
    _bounded_integer("offset", offset, 0, 1_000_000)
    _bounded_integer("context", context, 0, 10)
    identity = _job_id(job_id)
    with session.no_autoflush:
        row = session.execute(select(Job.logs).where(Job.id == identity)).one_or_none()
    if row is None:
        raise JobNotFoundError(f"Job {identity} not found")
    logs = row[0]
    needle = query.casefold()
    indices = [i for i, entry in enumerate(logs)
               if needle in json.dumps(entry, sort_keys=True, ensure_ascii=False).casefold()]

    def reference(index: int) -> dict[str, Any]:
        entry = logs[index]
        return {"line": index + 1, "event_id": entry.get("id"), "entry": deepcopy(entry)}

    selected = indices[offset:offset + limit]
    next_offset = offset + len(selected)
    return {
        "job_id": str(identity), "query": query, "total_matches": len(indices),
        "offset": offset, "next_offset": next_offset if next_offset < len(indices) else None,
        "matches": [
            {"match": reference(i),
             "before": [reference(j) for j in range(max(0, i - context), i)],
             "after": [reference(j) for j in range(i + 1, min(len(logs), i + context + 1))]}
            for i in selected
        ],
    }


def get_matching_runbooks(
    *, error_code: str | None = None, runbook_id: str | None = None,
    version: int | None = None,
) -> list[dict[str, Any]]:
    """Exact catalog matching by error code and/or ID, optionally version.

    Selectors combine with AND. Unknown selectors return []; no permissive
    fallback is inferred. Returned policies include their full preconditions,
    verification and escalation rules. Retrieval never authorizes an action.
    """
    if error_code is None and runbook_id is None:
        raise ValueError("Provide error_code or runbook_id")
    for name, value in (("error_code", error_code), ("runbook_id", runbook_id)):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 200):
            raise ValueError(f"{name} must contain 1–200 characters and not be blank")
    if version is not None:
        _bounded_integer("version", version, 1, 2_147_483_647)
    books = sorted(load_runbooks(), key=lambda book: (book.id, book.version))
    return [book.model_dump(mode="json") for book in books
            if (error_code is None or error_code in book.error_codes)
            and (runbook_id is None or runbook_id == book.id)
            and (version is None or version == book.version)]
