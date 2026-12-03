"""Explicit development commands; importing or starting the API never seeds data."""

import argparse

from sqlalchemy.orm import Session

from app.catalog import seed_incidents
from app.config import Settings
from app.database import Base, make_engine
from app import models  # noqa: F401 -- register all tables before create_all


def main() -> None:
    parser = argparse.ArgumentParser(description="RecoverFlow development database tools")
    parser.add_argument("command", choices=["init-db", "seed"])
    args = parser.parse_args()
    engine = make_engine(str(Settings().database_url))
    try:
        if args.command == "init-db":
            Base.metadata.create_all(engine)
            print("Database tables initialized (existing tables preserved).")
        else:
            with Session(engine) as session, session.begin():
                inserted = seed_incidents(session)
            print(f"Inserted {inserted} synthetic jobs; existing jobs preserved.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
