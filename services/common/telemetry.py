"""Shared observability setup for the demo services.

Every service gets:
- JSON structured logs on stdout, also shipped to Loki (push API) with request/trace ids
- Prometheus metrics: request counter, latency histogram, error counter, build info
- OpenTelemetry traces exported over OTLP to the collector (forwarded to Jaeger)
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import traceback
import uuid
from contextvars import ContextVar
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
user_id_var: ContextVar[str] = ContextVar("user_id", default="-")

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled", ["service", "method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0),
)
APP_ERRORS = Counter("app_errors_total", "Unhandled application errors", ["service", "exception"])
BUILD_INFO = Gauge("app_build_info", "Deployed build", ["service", "version"])


def deployed_version(service: str) -> str:
    marker = Path(__file__).resolve().parent.parent / service / ".deployed"
    try:
        return marker.read_text().strip() or "unknown"
    except OSError:
        return os.getenv("SERVICE_VERSION", "unknown")


class LokiHandler(logging.Handler):
    """Batches JSON log lines and pushes them to Loki from a background thread."""

    def __init__(self, url: str, service: str):
        super().__init__()
        self.url = url.rstrip("/") + "/loki/api/v1/push"
        self.service = service
        self.q: queue.Queue = queue.Queue(maxsize=10000)
        threading.Thread(target=self._run, daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put_nowait((str(time.time_ns()), record.levelname.lower(), self.format(record)))
        except queue.Full:
            pass

    def _run(self) -> None:
        client = httpx.Client(timeout=5)
        while True:
            time.sleep(1.0)
            batch = []
            while not self.q.empty() and len(batch) < 2000:
                batch.append(self.q.get_nowait())
            if not batch:
                continue
            streams: dict[str, list] = {}
            for ts, level, line in batch:
                streams.setdefault(level, []).append([ts, line])
            payload = {
                "streams": [
                    {"stream": {"service": self.service, "level": lvl}, "values": vals}
                    for lvl, vals in streams.items()
                ]
            }
            try:
                client.post(self.url, json=payload)
            except httpx.HTTPError:
                pass


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span().get_span_context()
        doc = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "service": self.service,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
            "user_id": user_id_var.get(),
            "trace_id": format(span.trace_id, "032x") if span.is_valid else None,
            "span_id": format(span.span_id, "016x") if span.is_valid else None,
        }
        for key, val in getattr(record, "fields", {}).items():
            doc[key] = val
        if record.exc_info:
            doc["exception"] = record.exc_info[0].__name__
            doc["stacktrace"] = "".join(traceback.format_exception(*record.exc_info))
        return json.dumps(doc)


def setup(service: str, app: FastAPI) -> logging.Logger:
    version = deployed_version(service)
    BUILD_INFO.labels(service=service, version=version).set(1)

    logger = logging.getLogger(service)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = JsonFormatter(service)
    stdout = logging.StreamHandler()
    stdout.setFormatter(fmt)
    logger.addHandler(stdout)
    if loki := os.getenv("LOKI_URL"):
        lh = LokiHandler(loki, service)
        lh.setFormatter(fmt)
        logger.addHandler(lh)

    provider = TracerProvider(
        resource=Resource.create({"service.name": service, "service.version": version})
    )
    if endpoint := os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True)))
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()

    @app.middleware("http")
    async def observe(request: Request, call_next):
        route_path = request.url.path
        if route_path in ("/metrics", "/healthz"):
            return await call_next(request)
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        request_id_var.set(rid)
        user_id_var.set(request.headers.get("x-user-id", "-"))
        span = trace.get_current_span()
        span.set_attribute("request.id", rid)
        span.set_attribute("user.id", user_id_var.get())
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - convert to a 500 and record it
            APP_ERRORS.labels(service=service, exception=type(exc).__name__).inc()
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            logger.error(
                "unhandled exception on %s %s: %s: %s",
                request.method,
                route_path,
                type(exc).__name__,
                exc,
                exc_info=True,
                extra={"fields": {"endpoint": route_path, "status": 500}},
            )
            response = JSONResponse({"error": type(exc).__name__, "detail": str(exc)}, status_code=500)
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        route_label = getattr(route, "path", route_path)
        HTTP_REQUESTS.labels(service, request.method, route_label, str(response.status_code)).inc()
        HTTP_LATENCY.labels(service, route_label).observe(elapsed)
        response.headers["x-request-id"] = rid
        logger.info(
            "%s %s -> %s",
            request.method,
            route_label,
            response.status_code,
            extra={
                "fields": {
                    "endpoint": route_label,
                    "status": response.status_code,
                    "duration_ms": round(elapsed * 1000, 1),
                }
            },
        )
        return response

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"service": service, "version": version, "status": "ok"}

    # Instrument last: middleware added later wraps earlier middleware, and the server
    # span must enclose the logging middleware so log lines carry trace ids.
    FastAPIInstrumentor.instrument_app(app, excluded_urls="metrics,healthz")
    return logger


def propagation_headers() -> dict[str, str]:
    return {"x-request-id": request_id_var.get(), "x-user-id": user_id_var.get()}


class DownstreamError(Exception):
    """Raised when a downstream dependency fails or times out."""
