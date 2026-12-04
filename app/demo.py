"""Offline demonstration orchestration using the real API and lifecycle services.

Never resets jobs, writes outcomes, or bypasses policy. Repeated commands reuse the
existing investigation. The independent worker must complete A/B; D remains running.
"""
import argparse
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import make_engine
from app.investigator import InvestigationError, investigate_existing
from app.mock_agent import mock_agent
from app.models import Investigation, InvestigationStatus

SCENARIOS = {letter: UUID(f"00000000-0000-4000-8000-{number:012d}")
             for letter, number in (("A", 1), ("B", 2), ("C", 3), ("D", 5))}


class DemoError(RuntimeError):
    pass


def start_demo(scenario, *, engine, request):
    job_id = SCENARIOS[scenario]
    request("GET", f"/jobs/{job_id}")  # Require explicit bootstrap; do not seed on a request.
    with Session(engine) as session:
        investigation = session.scalar(select(Investigation).where(Investigation.job_id == job_id)
                                        .order_by(Investigation.created_at.desc(), Investigation.id.desc()))
        identity = investigation.id if investigation else None
        needs_diagnosis = investigation is None or (
            investigation.status not in {InvestigationStatus.RECOVERED, InvestigationStatus.ESCALATED}
            and not any(f.get("type") == "preliminary_llm_diagnosis" for f in investigation.findings))
    if identity is None:
        identity = UUID(request("POST", "/investigations", {"job_id": str(job_id)})["id"])
    if needs_diagnosis:
        with mock_agent() as agent, Session(engine) as session, session.begin():
            investigate_existing(identity, session=session, agent=agent, model="scripted-offline-demo")
    current = request("GET", f"/investigations/{identity}")
    if not current["recovery_attempts"] and current["status"] not in {"recovered", "escalated"}:
        request("POST", f"/investigations/{identity}/recovery")
        current = request("GET", f"/investigations/{identity}")
    return {"scenario": scenario, "mode": "offline-mock", "job_id": str(job_id),
            "investigation_id": str(identity), "state": current["recovery_state"],
            "attempt_ids": [a["id"] for a in current["recovery_attempts"]],
            "report_available": current["final_report"] is not None}


def main():
    parser = argparse.ArgumentParser(description="Start/read one offline synthetic demonstration; never reset existing evidence")
    parser.add_argument("scenario", choices=list(SCENARIOS))
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    engine = None

    def request(method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(args.base_url.rstrip("/") + path, data=data, method=method,
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            raise DemoError(f"API returned HTTP {error.code}; check initialization and the existing job/investigation state") from None
        except (URLError, OSError):
            raise DemoError("API unavailable; start the API and check its health") from None

    try:
        engine = make_engine(str(Settings().database_url))
        print(json.dumps(start_demo(args.scenario, engine=engine, request=request)))
    except (DemoError, InvestigationError) as error:
        parser.exit(1, f"Demo stopped: {error}. Existing evidence preserved.\n")
    except (ValidationError, SQLAlchemyError, ValueError):
        parser.exit(1, "Demo stopped: check database/configuration and run bootstrap. Existing evidence preserved.\n")
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
