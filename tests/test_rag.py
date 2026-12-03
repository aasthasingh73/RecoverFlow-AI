import pytest

from app.rag import SemanticRunbooks, runbook_sections


class FakeEmbeddings:
    """Explicit semantic fixture: synonyms share vectors, not a real encoder."""
    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        self.calls.append(texts)
        vectors = []
        for text in texts:
            text = text.lower()
            if any(word in text for word in ("stale", "abandoned", "workspace", "orphaned")):
                vectors.append([1.0, 0.0, 0.0, 0.0])
            elif any(word in text for word in ("schema", "malformed", "invalid input")):
                vectors.append([0.0, 1.0, 0.0, 0.0])
            elif any(word in text for word in ("unknown", "diagnostics")):
                vectors.append([0.0, 0.0, 1.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 0.0, 1.0])
        return vectors


def test_synonyms_sources_and_cache(tmp_path):
    embed = FakeEmbeddings()
    rag = SemanticRunbooks(embed, model="fake-v1", cache_dir=tmp_path)
    hits = rag.search("An abandoned process left an orphaned resource")
    assert hits and all(h["runbook_id"] == "stale-workspace-lock" for h in hits)
    source = {d.reference: d for d in runbook_sections()}
    for hit in hits:
        assert hit["text"] == source[hit["reference"]].text
        assert hit["version"] == source[hit["reference"]].version == 1
        assert hit["similarity"] == pytest.approx(1)
    assert len(embed.calls) == 2  # One document batch, one query.
    SemanticRunbooks(embed, model="fake-v1", cache_dir=tmp_path).search("malformed records")
    assert len(embed.calls) == 3  # Disk cache survives index instances.
    SemanticRunbooks(embed, model="fake-v2", cache_dir=tmp_path).search("malformed records")
    assert len(embed.calls) == 5  # Model change invalidates documents.


def test_missing_match_top_k_and_deterministic_order(tmp_path):
    rag = SemanticRunbooks(FakeEmbeddings(), model="fake", cache_dir=tmp_path)
    assert rag.search("astronomy telescope") == []
    assert len(rag.search("abandoned", top_k=1)) == 1
    assert rag.search("abandoned") == rag.search("abandoned")
    hits = rag.search("malformed records")
    assert hits[0]["runbook_id"] == "invalid-input"


def test_cache_content_invalidation_and_corruption(tmp_path, monkeypatch):
    embed = FakeEmbeddings()
    rag = SemanticRunbooks(embed, model="fake", cache_dir=tmp_path)
    rag.search("abandoned")
    documents = runbook_sections()
    documents[0] = documents[0].model_copy(update={"text": documents[0].text + " New policy evidence."})
    monkeypatch.setattr("app.rag.runbook_sections", lambda: documents)
    rag.search("abandoned")
    assert len(embed.calls[-2]) == 1
    for path in tmp_path.glob("*.json"):
        path.write_text("broken")
    rag.search("abandoned")
    assert len(embed.calls[-2]) == len(documents)


@pytest.mark.parametrize("vector", [[], [0, 0], [float("nan"), 1], [float("inf")], [True, 1]])
def test_invalid_vectors_rejected(tmp_path, vector):
    rag = SemanticRunbooks(lambda texts: [vector for _ in texts], model="fake", cache_dir=tmp_path)
    with pytest.raises(ValueError):
        rag.search("query")


def test_dimension_mismatch(tmp_path):
    def embed(texts):
        return [[1, 0, 0] if text == "query" else [1, 0] for text in texts]
    with pytest.raises(ValueError, match="dimension"):
        SemanticRunbooks(embed, model="fake", cache_dir=tmp_path).search("query")


@pytest.mark.parametrize("query,top_k", [("", 1), ("  ", 1), ("x" * 501, 1), ("x", 0), ("x", 6), ("x", True)])
def test_query_bounds(tmp_path, query, top_k):
    with pytest.raises(ValueError):
        SemanticRunbooks(FakeEmbeddings(), model="fake", cache_dir=tmp_path).search(query, top_k=top_k)
