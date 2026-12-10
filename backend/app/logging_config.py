import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger("musicbridge")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "event": record.msg,
        }
        for key in (
            "status_code",
            "migration_id",
            "phase",
            "status",
            "reason",
            "retry_after",
            "destination",
            "items",
            "present_on_check",
            "outcome",
        ):
            if hasattr(record, key):
                entry[key] = getattr(record, key)
        return json.dumps(entry)


@contextmanager
def application_logging(level: str) -> Iterator[None]:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    access_logger = logging.getLogger("uvicorn.access")
    yandex_logger = logging.getLogger("yandex_music")
    previous_level, previous_propagation = logger.level, logger.propagate
    access_disabled = access_logger.disabled
    yandex_level = yandex_logger.level

    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    # Uvicorn access logs can include secrets in request URLs.
    access_logger.disabled = True
    # The SDK can log whole response objects and raw response bodies at DEBUG.
    yandex_logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        yandex_logger.setLevel(yandex_level)
        access_logger.disabled = access_disabled
        logger.propagate = previous_propagation
        logger.setLevel(previous_level)
        logger.removeHandler(handler)
        handler.close()
