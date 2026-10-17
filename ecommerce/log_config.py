"""Asynchronous logging.

Request threads only put records on an in-memory queue. A background
QueueListener thread formats them and writes to disk or sends alert mail, so a
slow disk or SMTP server never delays a request.
"""

import atexit
import contextvars
import hashlib
import json
import logging
import os
import queue
import sys
import time
from logging.handlers import (
    QueueHandler,
    QueueListener,
    RotatingFileHandler,
    SMTPHandler,
    WatchedFileHandler,
)
from pathlib import Path

from django.conf import settings
from django.core.cache import cache

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_QUEUE = queue.Queue(-1)

# Set per request by core.middleware.RequestIDMiddleware.
request_id_var = contextvars.ContextVar("request_id", default="-")


class RequestIdFilter(logging.Filter):
    """Copies the current request id onto each record in the calling thread."""

    def filter(self, record):
        record.request_id = request_id_var.get()
        return True


class NonPreparingQueueHandler(QueueHandler):
    """Queues the raw record. The listener's handlers format it, so the JSON
    formatter still sees the structured record (QueueHandler's default would
    pre-format it to a string)."""

    def prepare(self, record):
        return record


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


class ThrottledSMTPHandler(SMTPHandler):
    """Mails each distinct message at most once per `window` seconds, so an
    error loop cannot flood the admin inbox."""

    def __init__(self, *args, window=300, **kwargs):
        super().__init__(*args, **kwargs)
        self.window = window
        self._last_sent = {}

    def emit(self, record):
        message = record.getMessage()
        if self._seen_recently(message):
            return
        super().emit(record)

    def _seen_recently(self, message: str) -> bool:
        """True if this message was already mailed within the window. The Django cache is
        tried first, so with Redis every gunicorn worker shares one record; the in-process dict
        is the fallback (and is pruned, so it cannot grow without bound)."""
        digest = hashlib.sha256(message.encode()).hexdigest()
        try:
            return not cache.add(f"critical-mail:{digest}", 1, timeout=self.window)
        except Exception:
            now = time.monotonic()
            self._last_sent = {k: t for k, t in self._last_sent.items() if now - t < self.window}
            if digest in self._last_sent:
                return True
            self._last_sent[digest] = now
            return False


def _build_handlers():
    formatter = JsonFormatter()

    if os.environ.get("LOG_TO_STDOUT", "").lower() in ("1", "true", "yes", "on"):
        out = logging.StreamHandler(sys.stdout)
        out.setLevel(logging.INFO)
        out.setFormatter(formatter)
        handlers = [out]
    else:
        LOG_DIR.mkdir(exist_ok=True)
        # Several processes (gunicorn workers, Celery) can write the same file, and Python's
        # own rotation is not safe for that. LOG_ROTATION=external leaves rotation to logrotate:
        # the handler appends and reopens the file when logrotate renames it. LOG_FILE_PREFIX
        # gives each service its own files, e.g. "worker-" gives logs/worker-app.log.
        prefix = os.environ.get("LOG_FILE_PREFIX", "")
        external = os.environ.get("LOG_ROTATION", "").lower() == "external"

        def file_handler(name):
            path = LOG_DIR / f"{prefix}{name}"
            if external:
                return WatchedFileHandler(path, encoding="utf-8")
            return RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")

        app_file = file_handler("app.log")
        app_file.setLevel(logging.INFO)
        app_file.setFormatter(formatter)

        error_file = file_handler("error.log")
        error_file.setLevel(logging.ERROR)
        error_file.setFormatter(formatter)
        handlers = [app_file, error_file]

    if settings.ADMIN_EMAIL:
        mail = ThrottledSMTPHandler(
            mailhost=(settings.EMAIL_HOST, settings.EMAIL_PORT),
            fromaddr=settings.SERVER_EMAIL,  # SMTPHandler speaks STARTTLS only, not implicit SSL
            toaddrs=[settings.ADMIN_EMAIL],
            subject="[ecommerce] critical error",
            credentials=(
                (settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD)
                if settings.EMAIL_HOST_USER
                else None
            ),
            secure=() if settings.EMAIL_USE_TLS else None,
        )
        mail.setLevel(logging.CRITICAL)
        mail.setFormatter(formatter)
        handlers.append(mail)

    return handlers


_listener = None


def start_async_logging():
    """Start the background listener once per process. Safe to call repeatedly."""
    global _listener
    if _listener is not None:
        return
    _listener = QueueListener(LOG_QUEUE, *_build_handlers(), respect_handler_level=True)
    _listener.start()
    atexit.register(stop_async_logging)


def stop_async_logging():
    global _listener
    if _listener is not None:
        _listener.stop()  # flushes records still queued
        _listener = None


def _restart_in_forked_child():
    """A forked process (a Celery prefork worker child, or gunicorn with --preload) inherits the
    queue but not the listener thread, so its log records would pile up and never be written.
    Give the child a fresh, empty queue and its own listener."""
    global _listener
    _listener = None
    LOG_QUEUE.__init__(-1)  # reset in place: the logging handlers hold this very object
    start_async_logging()


os.register_at_fork(after_in_child=_restart_in_forked_child)
