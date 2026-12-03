import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.catalog import seed_incidents
from app.config import Settings
from app.database import Base
from app.main import create_app


def pytest_addoption(parser):
    parser.addoption("--postgres", action="store_true", help="Run against TEST_DATABASE_URL in an isolated schema")


@pytest.fixture
def engine(request):
    if request.config.getoption("--postgres"):
        url = os.environ.get("TEST_DATABASE_URL")
        if not url or not url.startswith("postgresql+psycopg://"):
            pytest.fail("--postgres requires TEST_DATABASE_URL=postgresql+psycopg://...")
        admin_engine = create_engine(url)
        schema = f"test_{uuid4().hex}"
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        database_engine = admin_engine.execution_options(schema_translate_map={None: schema})
        try:
            Base.metadata.create_all(database_engine)
            yield database_engine
        finally:
            with admin_engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin_engine.dispose()
    else:
        database_engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )

        @event.listens_for(database_engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(database_engine)
        try:
            yield database_engine
        finally:
            database_engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as database_session:
        yield database_session


@pytest.fixture
def client(engine):
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://unused@localhost/unused")
    application = create_app(settings)
    with TestClient(application) as test_client:
        application.state.session_factory = sessionmaker(engine, expire_on_commit=False)
        with Session(engine) as database_session, database_session.begin():
            seed_incidents(database_session)
        yield test_client
