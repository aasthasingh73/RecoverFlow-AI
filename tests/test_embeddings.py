from types import SimpleNamespace

import pytest

from app.embeddings import LocalEmbeddings, _load_model, LOCAL_EMBEDDING_MODEL
from app.llm import LLMSettings, OpenRouterBackend, OPENROUTER_BASE_URL


def test_local_encoder_reuses_weights_and_normalizes(monkeypatch, tmp_path):
    loaded, encoded = [], []

    class Model:
        def encode(self, texts, **kwargs):
            encoded.append((texts, kwargs))
            return SimpleNamespace(tolist=lambda: [[1.0, 0.0] for _ in texts])

    def load(model, cache, offline):
        loaded.append((model, cache, offline))
        return Model()

    monkeypatch.setattr('app.embeddings._load_model', load)
    encoder = LocalEmbeddings(cache_dir=tmp_path, offline=True)
    assert encoder(["text"]) == [[1., 0.]]
    assert loaded[0] == (LOCAL_EMBEDDING_MODEL, str(tmp_path.resolve()), True)
    assert encoded[0][1]["normalize_embeddings"] is True
    assert encoded[0][1]["show_progress_bar"] is False
    assert encoder([]) == []


def test_defaults_pin_openrouter_and_ignore_openai_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-offline-placeholder")
    config = LLMSettings(_env_file=None, openrouter_api_key="offline-placeholder")
    backend = OpenRouterBackend(config)
    try:
        assert str(backend.client.base_url).rstrip('/') == OPENROUTER_BASE_URL
        assert config.llm_model == 'nvidia/nemotron-3.5-super-vl:free'
        assert config.embedding_model == LOCAL_EMBEDDING_MODEL
        assert not hasattr(backend, 'embed')  # No embedding HTTP path exists.
    finally:
        backend.close()


def test_vector_cache_invalidates_runbook_version(tmp_path, monkeypatch):
    from app.rag import SemanticRunbooks, runbook_sections
    from test_rag import FakeEmbeddings
    embed = FakeEmbeddings()
    rag = SemanticRunbooks(embed, model="fake", cache_dir=tmp_path)
    rag.search("abandoned")
    documents = runbook_sections()
    documents[0] = documents[0].model_copy(update={"version": 2})
    monkeypatch.setattr("app.rag.runbook_sections", lambda: documents)
    rag.search("abandoned")
    assert len(embed.calls[-2]) == 1
