"""Lazy adapter reusing the existing OpenRouter and local MiniLM investigator."""
from uuid import UUID
from sqlalchemy.orm import Session


def reinvestigate(job_id: UUID, context: dict, *, session: Session) -> dict:
    from app.config import AgentSettings
    if AgentSettings().reinvestigation_mode == "mock":
        from app.mock_agent import mock_agent
        with mock_agent() as agent:
            diagnosis, audit = agent.run(job_id, session=session, recovery_context=context)
            return {"result": diagnosis.model_dump(mode="json"), "audit": audit,
                    "model": "scripted-offline-demo", "usage": dict(agent.backend.usage)}
    from app.embeddings import LocalEmbeddings
    from app.investigator import Investigator
    from app.llm import LLMSettings, OpenRouterBackend
    from app.rag import SemanticRunbooks

    config = LLMSettings()
    backend = OpenRouterBackend(config)
    try:
        embeddings = LocalEmbeddings(config.embedding_model, cache_dir=config.embedding_model_cache_dir,
                                     offline=config.embedding_local_files_only)
        embeddings.load()
        rag = SemanticRunbooks(embeddings, model=config.embedding_model, cache_dir=config.embedding_cache_dir,
                              min_similarity=config.rag_min_similarity)
        agent = Investigator(backend, rag, timeout=config.investigation_timeout_seconds)
        diagnosis, audit = agent.run(job_id, session=session, recovery_context=context)
        return {"result": diagnosis.model_dump(mode="json"), "audit": audit,
                "model": config.llm_model, "usage": dict(backend.usage)}
    finally:
        backend.close()
