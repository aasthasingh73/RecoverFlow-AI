from copy import deepcopy
import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.catalog import load_incidents, seed_incidents
from app.investigator import Investigator, InvestigationError, investigate_existing
from app.models import Job, Investigation, RecoveryAttempt
from app.rag import SemanticRunbooks
from test_rag import FakeEmbeddings


def call(name, args):
    return {"role": "assistant", "tool_calls": [{"id": f"call-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}


def diagnosis(**changes):
    value = {
        "diagnosis": "Stale workspace lock blocks processing; no recovery has run.",
        "proposed_action": "cleanup_workspace_and_retry", "runbook_id": "stale-workspace-lock", "runbook_version": 1,
        "evidence": [{"kind": "metadata", "reference": "metadata:failure_details"},
                     {"kind": "log", "reference": "log:3:A-003"},
                     {"kind": "runbook", "reference": "stale-workspace-lock@1:action-0"}],
        "uncertainty": "Prior recovery count and current worker state require independent confirmation.",
        "next_steps": ["Confirm every precondition before seeking separate authorization."],
    }
    return {**value, **changes}


def steps(result=None):
    return [call("get_job_metadata", {}), call("search_job_logs", {"query": "stale", "limit": 2, "context": 1}),
            call("search_runbooks_semantic", {"query": "orphaned resource from abandoned worker", "top_k": 3}),
            {"role": "assistant", "content": json.dumps(result or diagnosis())}]


class ScriptedModel:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.required_requests = []
        self.offered_tools = []
        self.usage = {"prompt_tokens": 123, "completion_tokens": 45}

    def complete(self, messages, tools, schema, *, allow_tools, require_tools=False):
        self.requests.append((deepcopy(messages), allow_tools))
        self.required_requests.append(require_tools)
        self.offered_tools.append([tool["function"]["name"] for tool in tools])
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def investigation(session):
    seed_incidents(session)
    instance = Investigation(job_id=load_incidents()[0].job.id, findings=[{"existing": "preserved"}])
    session.add(instance)
    session.commit()
    return instance


def agent_for(tmp_path, responses):
    return Investigator(ScriptedModel(responses), SemanticRunbooks(FakeEmbeddings(), model="fake", cache_dir=tmp_path))


def test_persist_verified_preliminary_diagnosis_only(session, investigation, tmp_path):
    job = session.get(Job, investigation.job_id)
    original = (job.status, deepcopy(job.logs), deepcopy(job.failure_details), job.updated_at)
    agent = agent_for(tmp_path, steps())
    result = investigate_existing(investigation.id, session=session, agent=agent, model="mock")
    session.commit()
    session.expire_all()
    saved = session.get(Investigation, investigation.id)
    assert saved.findings[0] == {"existing": "preserved"}
    record = saved.findings[1]
    assert record["result"] == result.model_dump(mode="json")
    assert record["execution_authorized"] is False
    assert agent.backend.required_requests == [True, True, True, False]
    assert agent.backend.offered_tools[:3] == [["get_job_metadata"], ["search_job_logs"], ["search_runbooks_semantic"]]
    assert record["tool_calls"] == 3
    assert [step["name"] for step in record["tool_trace"]] == [
        "get_job_metadata", "search_job_logs", "search_runbooks_semantic"]
    assert all(step["success"] for step in record["tool_trace"])
    assert record["usage"]["prompt_tokens"] == 123
    assert record["evidence_sources"]
    assert saved.status == "pending" and saved.final_report is None
    assert session.scalar(select(func.count()).select_from(RecoveryAttempt)) == 0
    session.refresh(job)
    assert (job.status, job.logs, job.failure_details, job.updated_at) == original


@pytest.mark.parametrize("change", [
    {"evidence": [{"kind": "log", "reference": "log:999:made-up"}]},
    {"proposed_action": "cancel_job"}, {"runbook_version": 99},
    {"runbook_id": None}, {"evidence": []}, {"diagnosis": ""},
    {"evidence": [{"kind": "metadata", "reference": "metadata:id"}]},
])
def test_invalid_outputs_never_persist(session, investigation, tmp_path, change):
    with pytest.raises(InvestigationError):
        investigate_existing(investigation.id, session=session, agent=agent_for(tmp_path, steps(diagnosis(**change))), model="mock")
    assert investigation.findings == [{"existing": "preserved"}]
    assert investigation not in session.dirty


def test_semantic_similarity_does_not_permit_action_for_wrong_error(session, investigation, tmp_path):
    job = session.get(Job, investigation.job_id)
    job.failure_details = {"error_code": "INPUT_SCHEMA_INVALID"}
    session.commit()
    with pytest.raises(InvestigationError, match="exact error-code"):
        investigate_existing(investigation.id, session=session, agent=agent_for(tmp_path, steps()), model="mock")


def test_unknown_query_can_escalate_without_runbook(session, investigation, tmp_path):
    responses = steps(diagnosis(proposed_action="ESCALATE", runbook_id=None, runbook_version=None,
                                evidence=[{"kind": "log", "reference": "log:3:A-003"}]))
    responses[2] = call("search_runbooks_semantic", {"query": "astronomy telescope", "top_k": 1})
    result = investigate_existing(investigation.id, session=session, agent=agent_for(tmp_path, responses), model="mock")
    assert result.proposed_action == "ESCALATE"


def test_model_cannot_skip_retrieval(session, investigation, tmp_path):
    with pytest.raises(InvestigationError, match="all required"):
        agent_for(tmp_path, [steps()[-1]]).run(investigation.job_id, session=session)


def test_at_most_six_calls_and_seven_model_requests(session, investigation, tmp_path):
    agent = agent_for(tmp_path, [call("get_job_metadata", {})] * 7)
    with pytest.raises(InvestigationError, match="bounded"):
        agent.run(investigation.job_id, session=session)
    assert len(agent.backend.requests) == 7
    assert agent.backend.requests[-1][1] is False


def test_six_tools_then_final_is_allowed(session, investigation, tmp_path):
    responses = steps()
    agent = agent_for(tmp_path, [responses[0]] * 3 + responses)
    _, audit = agent.run(investigation.job_id, session=session)
    assert audit["tool_calls"] == 6
    assert agent.backend.requests[-1][1] is False


def test_parallel_calls_rejected(session, investigation, tmp_path):
    response = call("get_job_metadata", {})
    response["tool_calls"] *= 2
    with pytest.raises(InvestigationError, match="bounded"):
        agent_for(tmp_path, [response]).run(investigation.job_id, session=session)


def test_invalid_tool_consumes_budget_and_can_be_corrected(session, investigation, tmp_path):
    bad = call("search_job_logs", {"query": "stale", "limit": 500, "context": 100})
    agent = agent_for(tmp_path, [bad] + steps())
    _, audit = agent.run(investigation.job_id, session=session)
    assert audit["tool_calls"] == 4
    assert "error" in json.loads(agent.backend.requests[1][0][-1]["content"])


def test_provider_failure_hides_secret_and_does_not_persist(session, investigation, tmp_path):
    agent = agent_for(tmp_path, [RuntimeError("sensitive API key and request body")])
    with pytest.raises(InvestigationError) as error:
        investigate_existing(investigation.id, session=session, agent=agent, model="mock")
    assert "sensitive" not in str(error.value)
    assert investigation.findings == [{"existing": "preserved"}]


def test_deadline(session, investigation, tmp_path):
    agent = agent_for(tmp_path, steps())
    times = iter([0, 0, 200])
    agent.clock = lambda: next(times)
    with pytest.raises(InvestigationError, match="time budget"):
        agent.run(investigation.job_id, session=session)


def test_missing_investigation_never_calls_model(session, tmp_path):
    agent = agent_for(tmp_path, [])
    with pytest.raises(InvestigationError, match="not found"):
        investigate_existing(uuid4(), session=session, agent=agent, model="mock")
    assert agent.backend.requests == []


def test_dirty_session_rejected(session, investigation, tmp_path):
    identity = investigation.id
    investigation.findings = [{"pending": "change"}]
    with pytest.raises(InvestigationError, match="clean"):
        investigate_existing(identity, session=session, agent=agent_for(tmp_path, []), model="mock")


def test_changed_log_evidence_is_rejected(session, investigation, tmp_path):
    from sqlalchemy import update
    agent = agent_for(tmp_path, steps())
    original_complete = agent.backend.complete

    def complete(*args, **kwargs):
        response = original_complete(*args, **kwargs)
        if response.get("content"):
            session.execute(update(Job).where(Job.id == investigation.job_id).values(logs=[], updated_at=Job.updated_at))
        return response

    agent.backend.complete = complete
    with pytest.raises(InvestigationError, match="Log evidence changed"):
        investigate_existing(investigation.id, session=session, agent=agent, model="mock")
    assert investigation.findings == [{"existing": "preserved"}]


def test_job_bound_tool_rejects_cross_job_arguments(session, investigation, tmp_path):
    request = call("get_job_metadata", {"job_id": str(uuid4())})
    agent = agent_for(tmp_path, [request] + steps())
    _, audit = agent.run(investigation.job_id, session=session)
    assert audit["tool_calls"] == 4
    assert "error" in json.loads(agent.backend.requests[1][0][-1]["content"])


def test_proposal_for_nonfailed_job_is_rejected(session, investigation, tmp_path):
    job = session.get(Job, investigation.job_id)
    job.status = "succeeded"
    session.commit()
    with pytest.raises(InvestigationError, match="failed job"):
        investigate_existing(investigation.id, session=session, agent=agent_for(tmp_path, steps()), model="mock")


def test_oversized_tool_evidence_cannot_enter_prompt(session, investigation, tmp_path):
    job = session.get(Job, investigation.job_id)
    job.failure_details = {"message": "large evidence " * 3000}
    session.commit()
    agent = agent_for(tmp_path, steps())
    with pytest.raises(InvestigationError, match="all required"):
        agent.run(investigation.job_id, session=session)
    content = agent.backend.requests[1][0][-1]["content"]
    assert "error" in json.loads(content)
    assert len(content) < 1000
