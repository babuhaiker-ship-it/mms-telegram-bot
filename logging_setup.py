import logging
import logging.handlers
import json
import sys
import os
import contextvars
from datetime import datetime
from typing import Any, Dict, Optional
from pathlib import Path

# Context variables for async/thread-safe logging context
request_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("request_id", default=None)
user_id_var: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("user_id", default=None)
action_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("action", default=None)


class JSONLFormatter(logging.Formatter):
    """Formatter that outputs structured JSONL logs."""

    def format(self, record: logging.LogRecord) -> str:
        req_id = getattr(record, "request_id", None) or request_id_var.get()
        u_id = getattr(record, "user_id", None) or user_id_var.get()
        act = getattr(record, "action", None) or action_var.get()

        log_entry: Dict[str, Any] = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        if req_id:
            log_entry["request_id"] = req_id
        if u_id:
            log_entry["user_id"] = u_id
        if act:
            log_entry["action"] = act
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
        req_id = getattr(record, "request_id", None) or request_id_var.get()
        u_id = getattr(record, "user_id", None) or user_id_var.get()
        act = getattr(record, "action", None) or action_var.get()

        if req_id:
            base = f"[{req_id}] {base}"
        if u_id:
            base = f"[user:{u_id}] {base}"
        if act:
            base = f"[{act}] {base}"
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
    """Context manager for adding structured fields to log records using contextvars."""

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
        self.tokens = []

    def __enter__(self):
        if self.request_id is not None:
            self.tokens.append(request_id_var.set(self.request_id))
        if self.user_id is not None:
            self.tokens.append(user_id_var.set(self.user_id))
        if self.action is not None:
            self.tokens.append(action_var.set(self.action))
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        for token in self.tokens:
            try:
                token.var.reset(token)
            except Exception:
                pass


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
    extra = {}
    if action:
        extra["action"] = action
    if status:
        extra["status"] = status
    if user_id is not None:
        extra["user_id"] = user_id
    if request_id is not None:
        extra["request_id"] = request_id
    if duration_ms is not None:
        extra["duration_ms"] = duration_ms
    if details is not None:
        extra["details"] = details

    logger.log(level, f"{action} {status}", extra=extra)
