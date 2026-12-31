"""Structured JSON logging for the Dogar Portal.

Every log line is emitted as JSON with: timestamp, level, logger, message,
per-request context (method, path, status, duration_ms, tenant, user_id),
and a trace_id (UUID per request propagated via contextvars).
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Dict

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

# Per-request trace ID stored in a contextvar so it flows through
# async handlers and log formatters without manual threading.
_trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("dtc_trace_id", default="")

# Per-request Server-Timing split (tenant / db / total), durations only --
# zero PII (no SQL text, parameters, tenant slug, or user identifiers).
# The contextvar holds a *mutable* dict created by the outermost
# TenantResolverMiddleware: BaseHTTPMiddleware runs downstream in a copied
# context and sync endpoints run in a threadpool with a copied context, so
# rebinding a plain float contextvar downstream would never be visible to
# RequestLoggingMiddleware, whereas mutating this shared holder is.
_timing_var: contextvars.ContextVar = contextvars.ContextVar("dtc_timing", default=None)


def start_request_timing() -> dict:
    """Create the per-request timing holder (called by TenantResolver)."""
    holder = {"tenant_ms": 0.0, "db_ms": 0.0}
    _timing_var.set(holder)
    return holder


def set_tenant_ms(duration_ms: float) -> None:
    holder = _timing_var.get()
    if holder is not None:
        holder["tenant_ms"] = float(duration_ms)


def get_request_timing() -> dict:
    return _timing_var.get() or {"tenant_ms": 0.0, "db_ms": 0.0}


def format_server_timing(total_ms: float) -> str:
    """Render the Server-Timing header value (durations only, zero PII)."""
    timing = get_request_timing()
    return (
        f"tenant;dur={round(timing['tenant_ms'], 2)}, "
        f"db;dur={round(timing['db_ms'], 2)}, "
        f"total;dur={round(total_ms, 2)}"
    )


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    # Durations only: statement/parameters are deliberately never read.
    conn.info.setdefault("_dtc_query_start", []).append(time.perf_counter())


def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    stack = conn.info.get("_dtc_query_start")
    if not stack:
        return
    elapsed_ms = (time.perf_counter() - stack.pop()) * 1000
    holder = _timing_var.get()
    if holder is not None:
        holder["db_ms"] += elapsed_ms


def _handle_error(exception_context):
    # Failed queries never fire after_cursor_execute; clear the stale
    # timestamp stack so later queries are not mis-timed / leaked.
    conn = getattr(exception_context, "connection", None)
    if conn is not None:
        try:
            conn.info.pop("_dtc_query_start", None)
        except Exception:
            pass


# Tenant engines are created dynamically per tenant (app/core/tenancy.py
# _make_tenant_sessionmaker), so listen on the Engine *class*: every engine
# (control, tenant, ad-hoc) is covered, and outside a request the holder is
# absent so the listeners are a no-op.
from sqlalchemy import event as _sa_event  # noqa: E402
from sqlalchemy.engine import Engine as _SAEngine  # noqa: E402

_sa_event.listen(_SAEngine, "before_cursor_execute", _before_cursor_execute)
_sa_event.listen(_SAEngine, "after_cursor_execute", _after_cursor_execute)
_sa_event.listen(_SAEngine, "handle_error", _handle_error)


class JSONFormatter(logging.Formatter):
    """Emit logs as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj: Dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", "") or _trace_id_var.get(""),
            "source": {
                "file": record.pathname,
                "line": record.lineno,
            },
        }
        if hasattr(record, "extra"):
            log_obj.update(record.extra)
        if record.exc_info:
            log_obj["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_obj, default=str)


def configure_logging() -> None:
    """Set up the root logger with JSON formatting for all handlers."""
    root = logging.getLogger()
    # Remove any pre-existing default handler so we don't get duplicate lines
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    root.addHandler(handler)

    # LOG_LEVEL env var overrides default INFO
    level_str = os.getenv("LOG_LEVEL", "INFO").upper()
    root.setLevel(getattr(logging, level_str, logging.INFO))

    # Keep noisy third-party libs quiet
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("alembic").setLevel(logging.INFO)


def get_trace_id() -> str:
    """Return the current request's trace_id or a new one."""
    return _trace_id_var.get(None) or str(uuid.uuid4())


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Log every request with method, path, status, duration_ms, tenant, user_id, trace_id."""

    async def dispatch(self, request: Request, call_next):
        start = time.perf_counter()
        # Prefer the request_id from RequestIdMiddleware if it exists
        trace_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        _trace_id_var.set(trace_id)
        if _timing_var.get() is None:
            # Standalone use without TenantResolverMiddleware outermost.
            start_request_timing()

        tenant = ""
        user_id = None
        try:
            t = getattr(request.state, "tenant", None)
            if t:
                tenant = t.slug or t.company_name or ""
        except Exception:
            pass
        try:
            u = getattr(request.state, "user", None)
            if u:
                user_id = getattr(u, "id", None)
        except Exception:
            pass

        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["Server-Timing"] = format_server_timing(duration_ms)
        _slow = logging.getLogger("dtc.slow")
        if duration_ms > 2000:
            _slow.error(
                "slow request %s %s status=%s duration_ms=%s",
                request.method, request.url.path, response.status_code, duration_ms,
            )
        elif duration_ms > 500:
            _slow.warning(
                "slow request %s %s status=%s duration_ms=%s",
                request.method, request.url.path, response.status_code, duration_ms,
            )

        log = logging.getLogger("dtc.request")
        log.info(
            "%(method)s %(path)s → %(status)s %(duration_ms)sms",
            {
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": duration_ms,
                "tenant": tenant,
                "user_id": user_id,
                "trace_id": trace_id,
            },
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": duration_ms,
                "tenant": tenant,
                "user_id": user_id,
                "trace_id": trace_id,
            },
        )
        return response
