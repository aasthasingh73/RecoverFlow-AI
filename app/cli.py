"""Explicit development commands; importing or starting the API never seeds data."""

import argparse
import json
import sys
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.catalog import seed_incidents
from app.config import Settings
from app.database import Base, make_engine
from app import models  # noqa: F401 -- register all tables before create_all


def main() -> None:
    parser = argparse.ArgumentParser(description="RecoverFlow development database tools")
    parser.add_argument("command", choices=["init-db", "seed", "investigate"])
    parser.add_argument("investigation_id", nargs="?", type=UUID)
    args = parser.parse_args()
    if args.command == "investigate" and args.investigation_id is None:
        parser.error("investigate requires an existing investigation UUID")
    if args.command != "investigate" and args.investigation_id is not None:
        parser.error("investigation_id is only used by investigate")
    engine = make_engine(str(Settings().database_url))
    try:
        if args.command == "init-db":
            Base.metadata.create_all(engine)
            print("Database tables initialized (existing tables preserved).")
        elif args.command == "investigate":
            # Lazy imports keep Task 1 CLI commands independent of LLM settings.
            from app.investigator import Investigator, InvestigationError, investigate_existing
            from app.llm import LLMSettings, OpenRouterBackend
            from app.embeddings import LocalEmbeddings
            from app.rag import SemanticRunbooks
            from pydantic import ValidationError

            backend = None
            try:
                config = LLMSettings()
                backend = OpenRouterBackend(config)
                embeddings = LocalEmbeddings(config.embedding_model, cache_dir=config.embedding_model_cache_dir,
                                             offline=config.embedding_local_files_only)
                embeddings.load()  # Download/warm once before the bounded investigation loop.
                rag = SemanticRunbooks(embeddings, model=config.embedding_model,
                                      cache_dir=config.embedding_cache_dir,
                                      min_similarity=config.rag_min_similarity)
                agent = Investigator(backend, rag, timeout=config.investigation_timeout_seconds)
                with Session(engine) as session, session.begin():
                    investigate_existing(args.investigation_id, session=session, agent=agent, model=config.llm_model)
                print("Preliminary findings saved. No actions authorized or executed.")
            except InvestigationError as error:
                parser.exit(1, f"Investigation failed: {error}. No findings saved.\n")
            except (ValidationError, SQLAlchemyError):
                parser.exit(1, "Investigation failed: check configuration, evidence, and provider availability. No findings saved.\n")
            finally:
                if backend is not None:
                    print("LLM token usage (local embeddings are not billed): " + json.dumps(backend.usage), file=sys.stderr)
                    backend.close()
        else:
            with Session(engine) as session, session.begin():
                inserted = seed_incidents(session)
            print(f"Inserted {inserted} synthetic jobs; existing jobs preserved.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
