"""Small structured application logs. Never attach evidence, credentials or exceptions."""
from datetime import datetime, timezone
import json
import logging


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "level": record.levelname,
                           "logger": record.name, "event": record.getMessage(),
                           **getattr(record, "event_fields", {})}, default=str)


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def log_event(logger, name, **fields):
    logger.info(name, extra={"event_fields": fields})
