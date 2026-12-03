import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI

from app import cli
from app.investigator import Diagnosis, TOOLS
from app.llm import LLMSettings, OpenRouterBackend, OPENROUTER_BASE_URL, ProviderError
from app.models import Investigation


def test_sdk_transport_uses_configured_models_schema_and_usage(tmp_path):
    settings = LLMSettings(_env_file=None, openrouter_api_key="offline-test-placeholder",
                           llm_model="configured-chat", embedding_model="configured-embedding")
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append((request.url, payload))
        assert request.url.host == "openrouter.ai"
        return httpx.Response(200, json={"id": "offline", "object": "chat.completion", "created": 1,
            "model": "configured-chat", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}})

    backend = OpenRouterBackend(settings)
    backend.client.close()
    backend.client = OpenAI(api_key="offline-test-placeholder", base_url=OPENROUTER_BASE_URL, max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    try:
        backend.complete([{"role": "user", "content": "test"}], TOOLS, Diagnosis.model_json_schema(), allow_tools=False)
        payload = requests[0][1]
        assert payload["model"] == "configured-chat"
        assert payload["tool_choice"] == "none"
        assert "parallel_tool_calls" not in payload
        assert payload["response_format"]["json_schema"]["strict"] is True
        assert payload["max_tokens"] == 2000
        assert payload["reasoning"] == {"enabled": False}
        assert payload["provider"]["require_parameters"] is True
        assert payload["provider"]["max_price"] == {"prompt": 0, "completion": 0}
        backend.complete([], TOOLS, Diagnosis.model_json_schema(), allow_tools=True, require_tools=True)
        assert requests[1][1]["tool_choice"] == "required"
        assert backend.usage == {"embedding_tokens": 0, "prompt_tokens": 20, "completion_tokens": 8}
    finally:
        backend.close()


def test_llm_key_optional_for_task1_but_required_for_agent(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-offline-placeholder")
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        LLMSettings(_env_file=None)


def test_cli_requires_investigation_id(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cli", "investigate"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


def test_cli_commits_preliminary_findings(engine, session, monkeypatch, tmp_path):
    from app.catalog import load_incidents, seed_incidents
    import app.llm
    import app.embeddings
    from test_investigator import ScriptedModel, steps
    from test_rag import FakeEmbeddings

    seed_incidents(session)
    investigation = Investigation(job_id=load_incidents()[0].job.id)
    session.add(investigation)
    session.commit()
    identity = investigation.id
    backend = ScriptedModel(steps())
    embeddings = FakeEmbeddings()
    embeddings.load = lambda: None
    monkeypatch.setattr(app.embeddings, "LocalEmbeddings", lambda *args, **kwargs: embeddings)
    backend.close = lambda: None
    monkeypatch.setattr(app.llm, "LLMSettings", lambda: SimpleNamespace(
        embedding_model="fake", llm_model="mock", embedding_cache_dir=tmp_path,
        embedding_model_cache_dir=tmp_path, embedding_local_files_only=True,
        rag_min_similarity=.3, investigation_timeout_seconds=180))
    monkeypatch.setattr(app.llm, "OpenRouterBackend", lambda settings: backend)
    monkeypatch.setattr(cli, "make_engine", lambda url: engine)
    monkeypatch.setattr(cli, "Settings", lambda: SimpleNamespace(database_url="unused"))
    monkeypatch.setattr(sys, "argv", ["cli", "investigate", str(identity)])
    # Use the pytest-owned engine after CLI disposal by retaining the session's connection.
    monkeypatch.setattr(engine, "dispose", lambda: None)
    cli.main()
    session.expire_all()
    saved = session.get(Investigation, identity)
    assert saved.findings[0]["type"] == "preliminary_llm_diagnosis"
    assert saved.status == "pending" and saved.final_report is None


@pytest.mark.parametrize("finish,refusal", [("length", None), ("stop", "cannot comply")])
def test_sdk_rejects_truncation_and_refusal(finish, refusal):
    settings = LLMSettings(_env_file=None, openrouter_api_key="offline-test-placeholder")
    backend = OpenRouterBackend(settings)
    backend.client.close()

    def handle(request):
        return httpx.Response(200, json={"id": "offline", "object": "chat.completion", "created": 1,
            "model": "mock", "choices": [{"index": 0, "finish_reason": finish,
            "message": {"role": "assistant", "content": "{}", "refusal": refusal}}]})

    backend.client = OpenAI(api_key="offline-test-placeholder", base_url=OPENROUTER_BASE_URL, max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    try:
        with pytest.raises(ProviderError, match="refused or did not complete"):
            backend.complete([], TOOLS, Diagnosis.model_json_schema(), allow_tools=False)
    finally:
        backend.close()


def test_provider_errors_hide_response_body():
    backend = OpenRouterBackend(LLMSettings(_env_file=None, openrouter_api_key="offline-test-placeholder"))
    backend.client.close()
    backend.client = OpenAI(api_key="offline-test-placeholder", base_url=OPENROUTER_BASE_URL, max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            429, json={"error": {"message": "sensitive request body must not leak"}}))))
    try:
        with pytest.raises(ProviderError) as error:
            backend.complete([], TOOLS, Diagnosis.model_json_schema(), allow_tools=False)
        assert str(error.value) == "OpenRouter request failed with HTTP 429"
    finally:
        backend.close()
