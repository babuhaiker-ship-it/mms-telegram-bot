import logging
import logging.handlers
import json
import sys
import os
from datetime import datetime
from typing import Any, Dict, Optional
from pathlib import Path


class JSONLFormatter(logging.Formatter):
    """Formatter that outputs structured JSONL logs."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: Dict[str, Any] = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        if hasattr(record, "request_id"):
            log_entry["request_id"] = record.request_id
        if hasattr(record, "user_id"):
            log_entry["user_id"] = record.user_id
        if hasattr(record, "action"):
            log_entry["action"] = record.action
        if hasattr(record, "status"):
            log_entry["status"] = record.status
        if hasattr(record, "duration_ms"):
            log_entry["duration_ms"] = record.duration_ms
        if hasattr(record, "details"):
            log_entry["details"] = record.details
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_entry, ensure_ascii=False)


class HumanFormatter(logging.Formatter):
    """Human-readable formatter for console/file logs."""

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        if hasattr(record, "request_id"):
            base = f"[{record.request_id}] {base}"
        if hasattr(record, "user_id"):
            base = f"[user:{record.user_id}] {base}"
        if hasattr(record, "action"):
            base = f"[{record.action}] {base}"
        return base


def setup_logging(
    log_dir: str = "logs",
    log_level: str = "INFO",
    jsonl_file: str = "events_log.jsonl",
    human_file: str = "bot_log.log",
) -> tuple[logging.Logger, logging.Logger]:
    """
    Configure structured JSONL logging and human-readable logging.
    Returns (main_logger, events_logger).
    """
    Path(log_dir).mkdir(parents=True, exist_ok=True)

    # Main logger (human-readable)
    main_logger = logging.getLogger("mms_bot")
    main_logger.setLevel(getattr(logging, log_level.upper()))
    main_logger.handlers.clear()

    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(
        HumanFormatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    main_logger.addHandler(console_handler)

    # Rotating file handler (human-readable)
    file_handler = logging.handlers.RotatingFileHandler(
        Path(log_dir) / human_file,
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        HumanFormatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    main_logger.addHandler(file_handler)

    # Events logger (JSONL - structured)
    events_logger = logging.getLogger("mms_bot.events")
    events_logger.setLevel(getattr(logging, log_level.upper()))
    events_logger.handlers.clear()
    events_logger.propagate = False  # Don't propagate to root

    # JSONL file handler
    jsonl_handler = logging.handlers.RotatingFileHandler(
        Path(log_dir) / jsonl_file,
        maxBytes=50 * 1024 * 1024,  # 50MB
        backupCount=10,
        encoding="utf-8",
    )
    jsonl_handler.setFormatter(JSONLFormatter())
    events_logger.addHandler(jsonl_handler)

    return main_logger, events_logger


def get_loggers() -> tuple[logging.Logger, logging.Logger]:
    """Get the configured loggers (call after setup_logging)."""
    return logging.getLogger("mms_bot"), logging.getLogger("mms_bot.events")


class LogContext:
    """Context manager for adding structured fields to log records."""

    def __init__(
        self,
        logger: logging.Logger,
        request_id: Optional[str] = None,
        user_id: Optional[int] = None,
        action: Optional[str] = None,
    ):
        self.logger = logger
        self.request_id = request_id
        self.user_id = user_id
        self.action = action
        self.old_factory = logging.getLogRecordFactory()

    def __enter__(self):
        def record_factory(*args, **kwargs):
            record = self.old_factory(*args, **kwargs)
            if self.request_id:
                record.request_id = self.request_id
            if self.user_id:
                record.user_id = self.user_id
            if self.action:
                record.action = self.action
            return record

        logging.setLogRecordFactory(record_factory)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        logging.setLogRecordFactory(self.old_factory)


def log_event(
    logger: logging.Logger,
    action: str,
    status: str,
    user_id: Optional[int] = None,
    request_id: Optional[str] = None,
    duration_ms: Optional[float] = None,
    details: Optional[Dict] = None,
    level: int = logging.INFO,
):
    """Log a structured event with all metadata."""
    extra = {
        "action": action,
        "status": status,
    }
    if user_id is not None:
        extra["user_id"] = user_id
    if request_id is not None:
        extra["request_id"] = request_id
    if duration_ms is not None:
        extra["duration_ms"] = duration_ms
    if details is not None:
        extra["details"] = details

    logger.log(level, f"{action} {status}", extra=extra)