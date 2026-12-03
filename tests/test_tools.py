from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from app.catalog import load_incidents, load_runbooks, seed_incidents
from app.models import Job, JobStatus
from app.tools import (
    JobNotFoundError, get_job_metadata, get_matching_runbooks, search_job_logs,
)


@pytest.fixture
def job(session):
    seed_incidents(session)
    session.commit()
    return session.get(Job, load_incidents()[0].job.id)


@pytest.mark.parametrize("status", list(JobStatus))
def test_metadata_supports_every_existing_status_without_logs(session, status):
    job = Job(name="metadata", status=status)
    session.add(job)
    session.commit()
    result = get_job_metadata(str(job.id), session=session)
    assert result == {
        "id": str(job.id), "name": "metadata", "status": status.value,
        "created_at": job.created_at.isoformat(), "updated_at": job.updated_at.isoformat(),
        "failure_details": None, "scheduler_metadata": None,
    }
    assert "logs" not in result


def test_metadata_preserves_failure_evidence_and_is_detached(session, job):
    result = get_job_metadata(job.id, session=session)
    assert result["failure_details"] == job.failure_details
    assert "expected_resolution" not in result
    result["failure_details"]["evidence_log_ids"].clear()
    assert job.failure_details["evidence_log_ids"] == ["A-002", "A-003"]


@pytest.mark.parametrize("reader", [get_job_metadata, lambda identity, **kw: search_job_logs(identity, "lock", **kw)])
def test_missing_and_invalid_jobs(session, reader):
    with pytest.raises(JobNotFoundError):
        reader(uuid4(), session=session)
    with pytest.raises(ValueError):
        reader("invalid", session=session)


def test_search_references_context_and_case_insensitive_details(session, job):
    result = search_job_logs(job.id, "STALE_WORKSPACE_LOCK", session=session)
    assert result["total_matches"] == 1
    hit = result["matches"][0]
    assert hit["match"] == {"line": 3, "event_id": "A-003", "entry": job.logs[2]}
    assert hit["before"] == [{"line": 2, "event_id": "A-002", "entry": job.logs[1]}]
    assert hit["after"] == []
    assert search_job_logs(job.id, "stale_workspace_lock", session=session) == {
        **result, "query": "stale_workspace_lock",
    }
    result["matches"][0]["match"]["entry"]["details"].clear()
    assert job.logs[2]["details"]["error_code"] == "STALE_WORKSPACE_LOCK"


def test_search_context_edges_and_irrelevant_literal_query(session, job):
    hit = search_job_logs(job.id, "A-001", context=10, session=session)["matches"][0]
    assert hit["before"] == []
    assert [entry["line"] for entry in hit["after"]] == [2, 3]
    for query in ("unrelated", ".*", "' OR 1=1 --"):
        result = search_job_logs(job.id, query, session=session)
        assert result["matches"] == []
        assert result["total_matches"] == 0
        assert result["next_offset"] is None


def test_large_logs_are_bounded_paginated_and_keep_stored_order(session):
    job = Job(name="large", logs=[{"id": f"event-{i}", "message": "needle"} for i in range(1000)])
    session.add(job)
    session.commit()
    result = search_job_logs(job.id, "needle", session=session)
    assert len(result["matches"]) == 10
    assert result["total_matches"] == 1000
    assert result["next_offset"] == 10
    assert sum(1 + len(hit["before"]) + len(hit["after"]) for hit in result["matches"]) == 29
    page = search_job_logs(job.id, "needle", offset=998, limit=50, context=0, session=session)
    assert [hit["match"]["line"] for hit in page["matches"]] == [999, 1000]
    assert all(hit["before"] == hit["after"] == [] for hit in page["matches"])
    assert page["next_offset"] is None
    assert search_job_logs(job.id, "needle", offset=1000, session=session)["matches"] == []


def test_empty_logs_and_missing_event_id(session):
    job = Job(name="empty")
    session.add(job)
    session.commit()
    assert search_job_logs(job.id, "anything", session=session)["matches"] == []
    job.logs = [{"message": "anything"}]
    session.commit()
    hit = search_job_logs(job.id, "anything", session=session)["matches"][0]["match"]
    assert hit["line"] == 1 and hit["event_id"] is None


@pytest.mark.parametrize("options", [
    {"query": ""}, {"query": "   "}, {"query": "x" * 501}, {"query": None},
    {"limit": 0}, {"limit": 51}, {"limit": True}, {"offset": -1},
    {"offset": 1.5}, {"context": -1}, {"context": 11},
])
def test_search_rejects_unbounded_or_invalid_options(session, options):
    with pytest.raises(ValueError):
        search_job_logs(uuid4(), session=session, **({"query": "x"} | options))


@pytest.mark.parametrize("book", load_runbooks(), ids=lambda book: book.id)
def test_exact_runbook_matching_preserves_policy(book):
    expected = book.model_dump(mode="json")
    assert get_matching_runbooks(error_code=book.error_codes[0]) == [expected]
    assert get_matching_runbooks(runbook_id=book.id, version=book.version) == [expected]
    assert "on_unmet_preconditions" in expected and "escalation_reason" in expected
    if book.authorized_actions:
        assert expected["authorized_actions"][0]["preconditions"]
        assert expected["authorized_actions"][0]["verification"]
        assert expected["authorized_actions"][0]["on_failure"] == "escalate"
    expected["error_codes"].clear()
    assert get_matching_runbooks(runbook_id=book.id)[0]["error_codes"] == book.error_codes


@pytest.mark.parametrize("selectors", [
    {"error_code": "unmatched"}, {"error_code": "stale_workspace_lock"},
    {"runbook_id": "../../.env"}, {"runbook_id": "stale-workspace-lock", "version": 99},
    {"runbook_id": "invalid-input", "error_code": "STALE_WORKSPACE_LOCK"},
])
def test_unmatched_runbooks_never_authorize_fallback(selectors):
    assert get_matching_runbooks(**selectors) == []


@pytest.mark.parametrize("selectors", [{}, {"error_code": ""}, {"runbook_id": " "},
                                            {"error_code": "x", "version": 0}])
def test_runbook_selectors_are_required_and_validated(selectors):
    with pytest.raises(ValueError):
        get_matching_runbooks(**selectors)


def test_reads_do_not_flush_write_or_mutate_session(session, job, engine):
    before = deepcopy(job.logs)
    job.name = "unflushed edit"
    pending = Job(name="unflushed new job")
    session.add(pending)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert get_job_metadata(job.id, session=session)["name"] != "unflushed edit"
        search_job_logs(job.id, "lock", session=session)
        get_matching_runbooks(error_code="STALE_WORKSPACE_LOCK")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    assert pending in session.new and job in session.dirty
    assert job.name == "unflushed edit" and job.logs == before
    session.rollback()
    assert session.scalar(select(Job.name).where(Job.id == job.id)) != "unflushed edit"
