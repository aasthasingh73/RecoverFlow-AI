"""Independent PostgreSQL poller. Run with python -m app.worker; no API background tasks."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import logging
import os
from pathlib import Path
import signal
import tempfile
from threading import Event

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings, WorkerSettings
from app.logging_config import configure_logging, log_event
from app.database import make_engine
from app.models import Investigation, RecoveryAttempt, RecoveryOutcome
from app.outcomes import OutcomeRequest, finalize_failed_recovery, process_outcome
from app.reinvestigation import reinvestigate
from app.simulator import OutcomeConflict, available_phase

logger = logging.getLogger(__name__)


def utcnow():
    return datetime.now(timezone.utc)


def _control(investigation, attempt_id):
    records = [f for f in investigation.findings if f.get("type") == "worker_control"
               and f.get("attempt_id") == str(attempt_id)]
    if len(records) > 1:
        raise OutcomeConflict("Ambiguous worker control records")
    return records[0] if records else {}


@contextmanager
def attempt_guard(engine, attempt_id):
    """Session advisory locks survive service commits and release on process/connection loss.

    SQLite's test-only equivalent uses an OS file lock, also released on process death.
    Neither guard holds a database transaction during provider calls.
    """
    if engine.dialect.name == "postgresql":
        key = int.from_bytes(sha256(attempt_id.bytes).digest()[:8], "big", signed=True)
        with engine.connect() as connection:
            try:
                acquired = connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
                connection.commit()
            except BaseException:
                connection.invalidate()  # Never return a potentially locked backend to the pool.
                raise
            try:
                yield bool(acquired)
            finally:
                if acquired and not connection.invalidated:
                    try:
                        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                        connection.commit()
                    except BaseException:
                        connection.invalidate()
                        raise
    elif engine.dialect.name == "sqlite":
        import fcntl

        identity = f"{engine.url.database}:{attempt_id}"
        digest = sha256(identity.encode()).hexdigest()
        path = Path(tempfile.gettempdir()) / f"recoverflow-worker-{digest}.lock"
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                pass
            yield acquired
        finally:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
    else:
        raise ValueError("Worker requires PostgreSQL (or SQLite for tests)")


class Worker:
    def __init__(self, engine, settings: WorkerSettings | None = None, *, investigator=reinvestigate,
                 stop: Event | None = None, clock=utcnow):
        self.engine = engine
        self.settings = settings or WorkerSettings()
        self.investigator = investigator
        self.stop = stop if stop is not None else Event()
        self.clock = clock

    def _due(self, investigation, attempt, now):
        control = _control(investigation, attempt.id)
        if control.get("halted"):
            return False
        next_poll = control.get("next_poll_at")
        return next_poll is None or now >= datetime.fromisoformat(next_poll)

    def _candidates(self):
        now = self.clock()
        statement = (select(Investigation, RecoveryAttempt).join(RecoveryAttempt)
                     .where(RecoveryAttempt.outcome.in_([RecoveryOutcome.PENDING, RecoveryOutcome.FAILED]))
                     .order_by(RecoveryAttempt.created_at, RecoveryAttempt.id))
        candidates = []
        with Session(self.engine) as session:
            for investigation, attempt in session.execute(statement).yield_per(self.settings.batch_size):
                if investigation.final_report is None and self._due(investigation, attempt, now):
                    candidates.append((investigation.id, attempt.id))
                    if len(candidates) >= self.settings.batch_size:
                        break
        return candidates

    def _save_control(self, investigation_id, attempt_id, **changes):
        # Lock only the investigation row, then release before entering Task 4 services.
        with Session(self.engine) as session, session.begin():
            if self.engine.dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))
            investigation = session.scalar(select(Investigation).where(Investigation.id == investigation_id)
                                           .with_for_update())
            old = _control(investigation, attempt_id)
            record = {**old, "type": "worker_control", "attempt_id": str(attempt_id), **changes}
            investigation.findings = [f for f in investigation.findings
                                      if not (f.get("type") == "worker_control" and
                                              f.get("attempt_id") == str(attempt_id))] + [record]

    def _handle(self, investigation_id, attempt_id):
        now = self.clock()
        with Session(self.engine) as session:
            investigation = session.get(Investigation, investigation_id)
            attempt = session.get(RecoveryAttempt, attempt_id)
            if investigation.final_report is not None or not self._due(investigation, attempt, now):
                return False
            audit = attempt.authorization_evidence
            if (audit.get("executor") != "deterministic_simulation_v1" or
                    audit.get("authorization", {}).get("decision") != "AUTHORIZED"):
                raise OutcomeConflict("Attempt lacks deterministic execution authorization")
            failed = attempt.outcome == RecoveryOutcome.FAILED
            if failed:
                claims = [f for f in investigation.findings if f.get("type") == "reinvestigation_claim"
                          and f.get("attempt_id") == str(attempt_id)]
                if len(claims) != 1:
                    raise OutcomeConflict("Failed attempt lacks a unique durable reinvestigation claim")
                deadline = datetime.fromisoformat(claims[0]["claimed_at"]) + timedelta(
                    seconds=self.settings.reinvestigation_grace_seconds)
                phase = None
            else:
                phase = available_phase(attempt, now)
        if failed:
            if now < deadline:
                self._save_control(investigation_id, attempt_id, next_poll_at=deadline.isoformat())
                return False
            with Session(self.engine) as session:
                finalize_failed_recovery(investigation_id, attempt_id, session=session)
        else:
            with Session(self.engine) as session:
                process_outcome(investigation_id, OutcomeRequest(attempt_id=attempt_id, phase=phase),
                                session=session, investigator=self.investigator)
        self._save_control(investigation_id, attempt_id, errors=0, halted=False,
                           last_error=None, next_poll_at=(self.clock() + timedelta(
                               seconds=self.settings.poll_seconds)).isoformat())
        return True

    def _error(self, investigation_id, attempt_id, *, transient):
        with Session(self.engine) as session:
            investigation = session.get(Investigation, investigation_id)
            count = _control(investigation, attempt_id).get("errors", 0) + 1
        halted = not transient or count >= self.settings.max_errors
        delay = min(self.settings.retry_seconds * 2 ** (count - 1), self.settings.max_backoff_seconds)
        self._save_control(investigation_id, attempt_id, errors=count, halted=halted,
                           last_error="transient_database_error" if transient else "invalid_or_unsupported_evidence",
                           next_poll_at=(self.clock() + timedelta(seconds=delay)).isoformat())
        logger.warning("Attempt %s worker processing %s", attempt_id, "halted" if halted else "deferred")

    def run_once(self):
        stats = {"processed": 0, "skipped": 0, "errors": 0}
        for investigation_id, attempt_id in self._candidates():
            if self.stop.is_set():
                break
            with attempt_guard(self.engine, attempt_id) as acquired:
                if not acquired:
                    stats["skipped"] += 1
                    continue
                try:
                    processed = self._handle(investigation_id, attempt_id)
                    stats["processed" if processed else "skipped"] += 1
                    if processed:
                        log_event(logger, "worker_attempt_processed", investigation_id=investigation_id, attempt_id=attempt_id)
                except OperationalError:
                    self._error(investigation_id, attempt_id, transient=True)
                    stats["errors"] += 1
                except Exception:
                    self._error(investigation_id, attempt_id, transient=False)
                    stats["errors"] += 1
        return stats

    def run(self):
        errors = 0
        while not self.stop.is_set():
            try:
                self.run_once()
                errors = 0
                delay = self.settings.poll_seconds
            except SQLAlchemyError:
                # No exception/request/connection text is logged: it can contain secrets.
                errors += 1
                logger.warning("Worker database cycle failed (%s/%s)", errors, self.settings.max_errors)
                if errors >= self.settings.max_errors:
                    return 1
                delay = min(self.settings.retry_seconds * 2 ** (errors - 1), self.settings.max_backoff_seconds)
            self.stop.wait(delay)
        return 0


def main():
    parser = argparse.ArgumentParser(description="Poll authorized synthetic recovery attempts independently of FastAPI")
    parser.add_argument("--once", action="store_true", help="Process one bounded polling batch and exit")
    args = parser.parse_args()
    configure_logging()
    engine = None
    stop = Event()
    previous_handlers = {}
    try:
        settings = WorkerSettings()
        engine = make_engine(str(Settings().database_url))
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        worker = Worker(engine, settings, stop=stop)
        logger.info("Worker started%s", " (single batch)" if args.once else "")
        if args.once:
            stats = worker.run_once()
            logger.info("Worker batch: %s", stats)
            return 1 if stats["errors"] else 0
        return worker.run()
    except (ValidationError, SQLAlchemyError, ValueError):
        logger.error("Worker stopped; check database, worker configuration and recorded evidence")
        return 1
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
