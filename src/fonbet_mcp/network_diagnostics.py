"""Allowlisted diagnostics for the shared Fonbet HTTP transport."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import socket
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import httpx

logger = logging.getLogger(__name__)
tool_id: ContextVar[str | None] = ContextVar("fonbet_diagnostic_tool_id", default=None)

_traced_request: ContextVar[bool] = ContextVar("fonbet_traced_request", default=False)


class NativeTransportFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # HTTPX INFO includes raw URLs and httpcore DEBUG includes headers.
        return not _traced_request.get() or record.levelno >= logging.WARNING


_native_transport_filter = NativeTransportFilter()


def protect_native_logs() -> None:
    for name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
                 "httpcore.proxy", "httpcore.socks"):
        logging.getLogger(name).addFilter(_native_transport_filter)


@contextmanager
def traced_request():
    token = _traced_request.set(True)
    try:
        yield
    finally:
        _traced_request.reset(token)


def configure_output() -> None:
    # Render's regular FastMCP RichHandler can wrap long lines.
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_TRACE_PHASES = {
    "connection.connect_tcp": "connect_tcp",
    "connection.start_tls": "tls_handshake",
    "proxy.start_tls": "tls_handshake",
    **{f"{protocol}.{event}": phase for protocol in ("http11", "http2") for event, phase in (
        ("send_request_headers", "send_headers"),
        ("send_request_body", "send_body"),
        ("receive_response_headers", "response_headers"),
        ("receive_response_body", "response_body"),
    )},
}

_TRANSPORT_ERRORS = (
    (httpx.ConnectTimeout, "ConnectTimeout", "connect_timeout", "Connection establishment timed out"),
    (httpx.ReadTimeout, "ReadTimeout", "read_timeout", "Reading from the upstream timed out"),
    (httpx.WriteTimeout, "WriteTimeout", "write_timeout", "Writing to the upstream timed out"),
    (httpx.PoolTimeout, "PoolTimeout", "pool_timeout", "Waiting for an HTTP connection slot timed out"),
    (httpx.ConnectError, "ConnectError", "connect_error", "Connection establishment failed"),
    (httpx.ReadError, "ReadError", "read_error", "Reading from the upstream failed"),
    (httpx.WriteError, "WriteError", "write_error", "Writing to the upstream failed"),
    (httpx.RemoteProtocolError, "RemoteProtocolError", "remote_protocol_error", "The upstream connection violated HTTP protocol"),
    (httpx.ProxyError, "ProxyError", "proxy_error", "The configured HTTP transport reported a proxy error"),
)


def ms(seconds: float) -> float | None:
    value = seconds * 1000
    return round(value, 3) if math.isfinite(value) else None


def tick() -> float:
    return asyncio.get_running_loop().time()


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def emit(event: str, **fields: Any) -> None:
    logger.info("%s", json.dumps({"event": event, **fields}, separators=(",", ":")))


def _causes(error: BaseException):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def _connection_cause(error: BaseException) -> tuple[str, str] | None:
    for cause in _causes(error):
        if isinstance(cause, socket.gaierror):
            return "dns_error", "The system address resolver failed"
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "tls_error", "TLS certificate verification failed"
        if isinstance(cause, ssl.SSLError):
            return "tls_error", "The TLS stack reported an error"
    return None


def error_fields(error: BaseException | None, *, trace_cause: tuple[str, str] | None = None) -> dict[str, Any]:
    if error is None:
        return {}
    if isinstance(error, httpx.HTTPStatusError):
        return {"exception_type": "HTTPStatusError", "error_code": http_error_code(error.response.status_code),
                "description": "Fonbet returned an unexpected HTTP status"}
    for kind, name, code, description in _TRANSPORT_ERRORS:
        if isinstance(error, kind):
            detected = _connection_cause(error) or trace_cause
            if detected is not None:
                code, description = detected
            return {"exception_type": name, "error_code": code, "description": description}
    cases = (
        (asyncio.CancelledError, "CancelledError", "cancelled", "The operation was cancelled"),
        (httpx.TransportError, "TransportError", "transport_error", "The HTTP transport failed"),
        (httpx.RequestError, "RequestError", "request_error", "The HTTP request failed"),
        (ValueError, "ValueError", "invalid_payload", "The request or response could not be decoded"),
    )
    for kind, name, code, description in cases:
        if isinstance(error, kind):
            return {"exception_type": name, "error_code": code, "description": description}
    # These are application errors. Importing the client here would create a cycle.
    name = type(error).__name__
    if name == "FonbetCooldownError":
        return {"exception_type": name, "error_code": "retry_after_cooldown",
                "description": "The shared Retry-After pause exceeds the retry budget"}
    return {"exception_type": "Exception", "error_code": "request_failed", "description": "The operation failed"}


def http_error_code(status: int) -> str:
    if status in (403, 429):
        return f"http_{status}"
    return "http_5xx" if 500 <= status < 600 else "http_error"


@contextmanager
def observe_tool():
    identifier = uuid4().hex
    token = tool_id.set(identifier)
    started = tick()
    outcome = "completed"
    try:
        yield
    except BaseException as error:
        outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
        raise
    finally:
        tool_id.reset(token)
        emit("fonbet_tool_complete", tool_id=identifier, elapsed_ms=ms(tick() - started), outcome=outcome)


class NetworkOperation:
    def __init__(self, kind: str) -> None:
        self.id = uuid4().hex
        self.kind = kind
        self.owner_tool_id = tool_id.get()
        self.started_at = timestamp()
        self.started = tick()
        self.attempts = 0
        self.slot_wait = self.rate_wait = self.http_time = self.backoff_time = self.parse_time = 0.0
        self.status: int | None = None
        self.last_error: dict[str, Any] = {}

    def record_attempt(
        self, attempt: AttemptTrace, retry_reason: str | None, planned: float, slept: float,
    ) -> None:
        self.slot_wait += attempt.slot_wait
        self.rate_wait += attempt.rate_wait
        self.backoff_time += slept
        if attempt.duration is None:
            return
        self.attempts += 1
        self.status = attempt.status
        self.http_time += attempt.duration
        self.last_error = error_fields(attempt.error, trace_cause=attempt.trace_cause)
        if not self.last_error and attempt.status is not None and attempt.status >= 400:
            self.last_error = {"error_code": http_error_code(attempt.status)}
        emit(
            "fonbet_http_attempt", operation_id=self.id, tool_id=self.owner_tool_id, kind=self.kind,
            attempt=attempt.number, started_at=attempt.started_at, ended_at=attempt.ended_at,
            duration_ms=ms(attempt.duration), http_status=attempt.status,
            slot_wait_ms=ms(attempt.slot_wait), rate_wait_ms=ms(attempt.rate_wait),
            phase_ms={phase: ms(duration) for phase, duration in attempt.phases.items()},
            trace_observed=bool(attempt.phases or attempt.failed_phase),
            failed_phase=attempt.failed_phase, retry_reason=retry_reason,
            retry_after_ms=attempt.retry_after_ms,
            backoff_ms=ms(planned) if retry_reason else None, backoff_elapsed_ms=ms(slept),
            **self.last_error,
        )

    def finish(self, error: BaseException | None) -> None:
        fields = {}
        if error is not None:
            fields = error_fields(error)
            # If HTTPX dropped the typed cause, preserve the trace's evidence.
            if isinstance(error, httpx.TransportError):
                fields = self.last_error or fields
        emit(
            "fonbet_http_operation", operation_id=self.id, tool_id=self.owner_tool_id, kind=self.kind,
            started_at=self.started_at, ended_at=timestamp(), elapsed_ms=ms(tick() - self.started),
            attempts=self.attempts, http_status=self.status,
            slot_wait_ms=ms(self.slot_wait), rate_wait_ms=ms(self.rate_wait),
            http_ms=ms(self.http_time), backoff_elapsed_ms=ms(self.backoff_time),
            parse_ms=ms(self.parse_time), outcome="success" if error is None else fields["error_code"],
            **fields,
        )


class AttemptTrace:
    def __init__(self, number: int) -> None:
        self.number = number
        self.status: int | None = None
        self.slot_wait = self.rate_wait = 0.0
        self.duration: float | None = None
        self.started_at: str | None = None
        self.ended_at: str | None = None
        self.retry_after_ms: float | None = None
        self.error: BaseException | None = None
        self.failed_phase: str | None = None
        self.trace_cause: tuple[str, str] | None = None
        self.phases: dict[str, float] = {}
        self._active: dict[str, float] = {}

    async def trace(self, name: str, info: dict[str, Any]) -> None:
        event, _, transition = name.rpartition(".")
        phase = _TRACE_PHASES.get(event)
        if phase is None:
            return
        if transition == "started":
            self._active[event] = tick()
        elif transition in ("complete", "failed"):
            start = self._active.pop(event, None)
            if start is not None:
                self.phases[phase] = self.phases.get(phase, 0) + tick() - start
            if transition == "failed":
                self.failed_phase = phase
                error = info.get("exception")
                if isinstance(error, BaseException):
                    self.trace_cause = _connection_cause(error) or self.trace_cause

    def retry_code(self, error: httpx.TransportError) -> str:
        return error_fields(error, trace_cause=self.trace_cause)["error_code"]


async def observe_response(response: httpx.Response) -> None:
    attempt = response.request.extensions.get("fonbet_network_attempt")
    if isinstance(attempt, AttemptTrace):
        attempt.status = response.status_code
