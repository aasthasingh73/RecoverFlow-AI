"""Opt-in, real local inference checks; download weights before enabling."""
import os

import pytest

from app.embeddings import LocalEmbeddings, LOCAL_EMBEDDING_MODEL
from app.rag import SemanticRunbooks, runbook_sections

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LOCAL_EMBEDDING_TESTS") != "1",
    reason="Set RUN_LOCAL_EMBEDDING_TESTS=1 after downloading MiniLM weights",
)


@pytest.mark.parametrize("query,expected", [
    ("An abandoned worker left a lock that blocks the workspace", "stale-workspace-lock"),
    ("The incoming records do not conform to the required input format", "invalid-input"),
    ("An unrecognized crash left insufficient evidence to identify a cause", "unknown-failure"),
    ("A telescope observes distant galaxies", None),
])
def test_real_local_semantic_paraphrases(query, expected, tmp_path):
    encoder = LocalEmbeddings(offline=True)
    rag = SemanticRunbooks(encoder, model=LOCAL_EMBEDDING_MODEL, cache_dir=tmp_path)
    hits = rag.search(query)
    if expected is None:
        assert hits == []
    else:
        assert hits[0]["runbook_id"] == expected
        sources = {d.reference: d.model_dump() for d in runbook_sections()}
        for hit in hits:
            assert {key: hit[key] for key in sources[hit["reference"]]} == sources[hit["reference"]]
        assert len(encoder([query])[0]) == 384
