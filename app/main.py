from contextlib import asynccontextmanager
import logging
from time import monotonic
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.logging_config import configure_logging, log_event
from app.config import Settings
from app.database import get_session, make_engine
from app.models import Investigation, Job, JobStatus
from app.schemas import InvestigationCreate, InvestigationRead, JobRead
from app.recovery import RecoveryResult, initiate_recovery
from app.outcomes import OutcomeRequest, OutcomeResult, process_outcome, finalize_failed_recovery
from app.reinvestigation import reinvestigate
from app.simulator import OutcomeConflict

logger = logging.getLogger(__name__)

SessionDep = Annotated[Session, Depends(get_session)]


def create_app(settings: Settings | None = None) -> FastAPI:
    try:
        settings = settings or Settings()
    except ValidationError:
        raise RuntimeError("Application configuration invalid; check the local environment") from None

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        configure_logging()
        engine = make_engine(str(settings.database_url))
        application.state.session_factory = sessionmaker(engine, expire_on_commit=False)
        try:
            yield
        finally:
            engine.dispose()

    application = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)

    application.state.reinvestigator = reinvestigate

    @application.middleware("http")
    async def record_request(request: Request, call_next):
        started = monotonic()
        response = await call_next(request)
        route = request.scope.get("route")
        log_event(logger, "api_response", endpoint=getattr(route, "name", "unmatched"),
                  status=response.status_code, elapsed_ms=round((monotonic() - started) * 1000, 2))
        return response

    @application.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # Validation locations/types remain useful without echoing arbitrary input values.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": list(item["loc"]), "type": item["type"], "msg": item["msg"]} for item in error.errors()]})

    @application.exception_handler(SQLAlchemyError)
    async def database_error(request, error):
        code = 409 if isinstance(error, IntegrityError) else (503 if isinstance(error, OperationalError) else 500)
        log_event(logger, "database_request_failed", status=code, error_type=type(error).__name__)
        return JSONResponse(status_code=code, content={"detail": "Database unavailable or state conflict; retry after checking service health."})

    @application.exception_handler(ValidationError)
    async def runtime_configuration_error(request, error):
        log_event(logger, "runtime_configuration_invalid")
        return JSONResponse(status_code=503, content={"detail": "Application configuration invalid; check the local environment."})

    @application.get("/health")
    def health(session: SessionDep, response: Response) -> dict[str, str]:
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "unhealthy", "database": "unavailable"}
        return {"status": "ok", "database": "ok"}

    @application.get("/jobs/{job_id}", response_model=JobRead)
    def read_job(job_id: UUID, session: SessionDep) -> Job:
        job = session.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @application.post(
        "/investigations", response_model=InvestigationRead, status_code=status.HTTP_201_CREATED,
    )
    def create_investigation(payload: InvestigationCreate, session: SessionDep) -> Investigation:
        job = session.get(Job, payload.job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status != JobStatus.FAILED:
            raise HTTPException(status_code=409, detail="Only failed jobs can be investigated")
        investigation = Investigation(job_id=job.id)
        session.add(investigation)
        session.commit()
        session.refresh(investigation)
        return investigation

    @application.get("/investigations/{investigation_id}", response_model=InvestigationRead)
    def read_investigation(investigation_id: UUID, session: SessionDep) -> Investigation:
        investigation = session.scalar(
            select(Investigation)
            .where(Investigation.id == investigation_id)
            .options(selectinload(Investigation.recovery_attempts))
        )
        if investigation is None:
            raise HTTPException(status_code=404, detail="Investigation not found")
        return investigation

    @application.post("/investigations/{investigation_id}/recovery", response_model=RecoveryResult)
    def request_recovery(investigation_id: UUID, session: SessionDep) -> RecoveryResult:
        try:
            return initiate_recovery(investigation_id, session=session)
        except LookupError:
            raise HTTPException(status_code=404, detail="Investigation not found") from None

    @application.post("/investigations/{investigation_id}/outcome", response_model=OutcomeResult)
    def request_outcome(investigation_id: UUID, payload: OutcomeRequest, session: SessionDep) -> OutcomeResult:
        try:
            return process_outcome(investigation_id, payload, session=session,
                                   investigator=application.state.reinvestigator)
        except LookupError:
            raise HTTPException(status_code=404, detail="Investigation or attempt not found") from None
        except OutcomeConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    @application.post("/investigations/{investigation_id}/recovery/{attempt_id}/finalize", response_model=OutcomeResult)
    def finalize_failure(investigation_id: UUID, attempt_id: UUID, session: SessionDep) -> OutcomeResult:
        try:
            return finalize_failed_recovery(investigation_id, attempt_id, session=session)
        except LookupError:
            raise HTTPException(status_code=404, detail="Investigation or attempt not found") from None
        except OutcomeConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    return application
