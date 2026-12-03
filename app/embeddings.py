"""Local Sentence Transformers encoder; no embedding API or credential required."""
from functools import lru_cache
from pathlib import Path

LOCAL_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"


@lru_cache(maxsize=2)
def _load_model(model: str, cache_dir: str, offline: bool):
    # Lazy import keeps Task 1 and ordinary mocked tests lightweight.
    from sentence_transformers import SentenceTransformer

    options = dict(device="cpu", cache_folder=cache_dir, trust_remote_code=False,
                   model_kwargs={"use_safetensors": True})
    try:
        return SentenceTransformer(model, local_files_only=True, **options)
    except OSError:
        if offline:
            raise
        # Hugging Face caches downloaded weights; subsequent loads are offline.
        return SentenceTransformer(model, local_files_only=False, **options)


class LocalEmbeddings:
    def __init__(self, model: str = LOCAL_EMBEDDING_MODEL, *,
                 cache_dir: Path = Path(".cache/sentence-transformers"), offline: bool = False):
        self.model, self.cache_dir, self.offline = model, cache_dir, offline

    def load(self):
        return _load_model(self.model, str(self.cache_dir.resolve()), self.offline)

    def __call__(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return self.load().encode(texts, batch_size=16, show_progress_bar=False,
                                  convert_to_numpy=True, normalize_embeddings=True).tolist()
