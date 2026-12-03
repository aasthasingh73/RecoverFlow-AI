"""Small, source-preserving cosine index with content/model keyed disk caching."""
from hashlib import sha256
import json
import math
from pathlib import Path
import tempfile
from typing import Callable

from pydantic import BaseModel, ConfigDict

from app.catalog import load_runbooks


class RunbookSection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    runbook_id: str
    version: int
    section: str
    text: str

    @property
    def reference(self) -> str:
        return f"{self.runbook_id}@{self.version}:{self.section}"


def runbook_sections() -> list[RunbookSection]:
    documents = []
    for book in sorted(load_runbooks(), key=lambda b: (b.id, b.version)):
        sections = [("overview", f"{book.title}. Error codes: {', '.join(book.error_codes)}. "
                     f"When evidence is missing: {book.on_unmet_preconditions}. {book.escalation_reason}")]
        for index, action in enumerate(book.authorized_actions):
            conditions = "; ".join(f"{p.field} must equal {json.dumps(p.equals)}" for p in action.preconditions)
            sections.append((f"action-{index}", f"{book.title}. Permitted action: {action.id}. "
                             f"Scope: {action.scope}. Maximum attempts: {action.max_attempts}. "
                             f"Required evidence: {conditions}. Steps: {', '.join(action.steps)}. "
                             f"Verification: {'; '.join(action.verification)}. On failure: {action.on_failure}."))
        documents.extend(RunbookSection(runbook_id=book.id, version=book.version, section=name, text=text)
                         for name, text in sections)
    return documents


def valid_vector(vector: list[float]) -> list[float]:
    if not vector or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector):
        raise ValueError("Invalid embedding vector")
    norm = math.sqrt(sum(v * v for v in vector))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("Invalid embedding norm")
    return [v / norm for v in vector]


class SemanticRunbooks:
    def __init__(self, embed: Callable[[list[str]], list[list[float]]], *, model: str,
                 cache_dir: Path, min_similarity: float = 0.3):
        if not -1 <= min_similarity <= 1:
            raise ValueError("min_similarity must be between -1 and 1")
        self.embed, self.model, self.cache_dir = embed, model, cache_dir
        self.min_similarity = min_similarity

    def _vectors(self, documents: list[RunbookSection]) -> list[list[float]]:
        keys = [sha256(json.dumps([self.model, d.model_dump()], sort_keys=True).encode()).hexdigest()
                for d in documents]
        vectors = [None] * len(documents)
        missing = []
        for i, key in enumerate(keys):
            try:
                vectors[i] = valid_vector(json.loads((self.cache_dir / f"{key}.json").read_text()))
            except (OSError, ValueError, TypeError):
                missing.append(i)
        if missing:
            generated = self.embed([documents[i].text for i in missing])
            if len(generated) != len(missing):
                raise ValueError("Embedding response count mismatch")
            normalized = [valid_vector(v) for v in generated]
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            for i, vector in zip(missing, normalized):
                vectors[i] = vector
                # Atomic replacement also tolerates concurrent CLI readers.
                with tempfile.NamedTemporaryFile(mode="w", dir=self.cache_dir, delete=False) as handle:
                    json.dump(vector, handle)
                    temporary = Path(handle.name)
                temporary.replace(self.cache_dir / f"{keys[i]}.json")
        return vectors

    def search(self, query: str, *, top_k: int = 3) -> list[dict]:
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ValueError("query must contain 1–500 nonblank characters")
        if type(top_k) is not int or not 1 <= top_k <= 5:
            raise ValueError("top_k must be between 1 and 5")
        documents = runbook_sections()
        vectors = self._vectors(documents)
        response = self.embed([query])  # Queries always use the same embedding model.
        if len(response) != 1:
            raise ValueError("Embedding response count mismatch")
        query_vector = valid_vector(response[0])
        if any(len(v) != len(query_vector) for v in vectors):
            raise ValueError("Embedding dimension mismatch; clear the cache")
        ranked = sorted(zip(documents, vectors), key=lambda pair: (
            -sum(a * b for a, b in zip(pair[1], query_vector)), pair[0].reference))
        return [{**doc.model_dump(), "reference": doc.reference, "similarity": score}
                for doc, vector in ranked[:top_k]
                if (score := sum(a * b for a, b in zip(vector, query_vector))) >= self.min_similarity]
