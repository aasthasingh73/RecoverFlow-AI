"""Explicit development commands; importing or starting the API never seeds data."""

import argparse
import json
import sys
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.catalog import seed_incidents, seed_demo_jobs
from app.config import Settings
from app.database import Base, make_engine
from app import models  # noqa: F401 -- register all tables before create_all


def main() -> None:
    parser = argparse.ArgumentParser(description="RecoverFlow development database tools")
    parser.add_argument("command", choices=["init-db", "seed", "bootstrap", "investigate"])
    parser.add_argument("investigation_id", nargs="?", type=UUID)
    parser.add_argument("--mock", action="store_true", help="Use the explicit offline scripted investigator, with toy embeddings")
    args = parser.parse_args()
    if args.mock and args.command != "investigate":
        parser.error("--mock is only used by investigate")
    if args.command == "investigate" and args.investigation_id is None:
        parser.error("investigate requires an existing investigation UUID")
    if args.command != "investigate" and args.investigation_id is not None:
        parser.error("investigation_id is only used by investigate")
    try:
        engine = make_engine(str(Settings().database_url))
    except (ValidationError, SQLAlchemyError):
        parser.exit(1, "Database configuration invalid; check the local environment.\n")
    try:
        if args.command == "init-db":
            Base.metadata.create_all(engine)
            print("Database tables initialized (existing tables preserved).")
        elif args.command == "bootstrap":
            Base.metadata.create_all(engine)
            with Session(engine) as session, session.begin():
                inserted = seed_incidents(session) + seed_demo_jobs(session)
            print(f"Database initialized; inserted {inserted} synthetic jobs. Existing data preserved.")
        elif args.command == "investigate":
            # Lazy imports keep Task 1 CLI commands independent of LLM settings.
            from app.investigator import Investigator, InvestigationError, investigate_existing
            from app.llm import LLMSettings, OpenRouterBackend
            from app.embeddings import LocalEmbeddings
            from app.rag import SemanticRunbooks

            backend = None
            try:
                if args.mock:
                    from app.mock_agent import mock_agent
                    with mock_agent() as agent, Session(engine) as session, session.begin():
                        investigate_existing(args.investigation_id, session=session, agent=agent,
                                             model="scripted-offline-demo")
                    print("Offline mock findings saved; no real LLM or MiniLM inference. No actions authorized or executed.")
                    return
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
            except (ValidationError, SQLAlchemyError, OSError):
                parser.exit(1, "Investigation failed: check configuration, evidence, and provider availability. No findings saved.\n")
            except Exception:
                parser.exit(1, "Investigation failed: provider or evidence unavailable. No findings saved.\n")
            finally:
                if backend is not None:
                    print("LLM token usage (local embeddings are not billed): " + json.dumps(backend.usage), file=sys.stderr)
                    backend.close()
        else:
            with Session(engine) as session, session.begin():
                inserted = seed_incidents(session)
            print(f"Inserted {inserted} synthetic jobs; existing jobs preserved.")
    except SQLAlchemyError:
        parser.exit(1, "Database operation failed; check connectivity and initialization.\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
