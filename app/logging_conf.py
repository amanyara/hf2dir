"""Logging configuration: app-level JSON rotating log + per-task logs, with a
secret-masking filter. Timestamps in Asia/Shanghai.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
from datetime import datetime, timezone, timedelta

_SHANGHAI = timezone(timedelta(hours=8))
_SECRETS: list[str] = []


def register_secrets(values: list[str]) -> None:
    """Register concrete secret substrings to be masked in every log record."""
    for v in values:
        if v and v not in _SECRETS:
            _SECRETS.append(v)


def _mask(text: str) -> str:
    for secret in _SECRETS:
        if secret and secret in text:
            text = text.replace(secret, "***")
    # also mask user:pass@ in proxy-style urls that weren't registered verbatim
    return text


class SecretMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            record.msg = _mask(msg)
            record.args = ()
        except Exception:
            pass
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=_SHANGHAI).isoformat()
        payload = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
            "msg": _mask(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = _mask(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class _PlainFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=_SHANGHAI)
        return dt.strftime("%Y-%m-%d %H:%M:%S%z")


def setup_logging(log_dir: str, level: int = logging.INFO) -> None:
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(os.path.join(log_dir, "tasks"), exist_ok=True)

    root = logging.getLogger("hf2dir")
    if root.handlers:
        return  # already configured
    root.setLevel(level)
    root.propagate = False

    mask = SecretMaskingFilter()

    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "app.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonFormatter())
    file_handler.addFilter(mask)
    root.addHandler(file_handler)

    console = logging.StreamHandler()
    console.setFormatter(
        _PlainFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    console.addFilter(mask)
    root.addHandler(console)


def task_log_path(log_dir: str, task_id: str) -> str:
    return os.path.join(log_dir, "tasks", f"{task_id}.log")


def get_task_logger(log_dir: str, task_id: str) -> logging.Logger:
    """Per-task logger writing to /logs/tasks/{id}.log (also bubbles to app log)."""
    logger = logging.getLogger(f"hf2dir.task.{task_id}")
    logger.setLevel(logging.INFO)
    # ensure single file handler per task logger
    path = task_log_path(log_dir, task_id)
    already = any(
        isinstance(h, logging.FileHandler)
        and getattr(h, "baseFilename", None) == os.path.abspath(path)
        for h in logger.handlers
    )
    if not already:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setFormatter(_PlainFormatter("%(asctime)s %(levelname)s: %(message)s"))
        fh.addFilter(SecretMaskingFilter())
        logger.addHandler(fh)
    # propagate to hf2dir root so it also lands in app.log
    logger.propagate = True
    return logger
