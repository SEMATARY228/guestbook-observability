import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field

from config import settings


def setup_logging() -> None:
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[
            *shared,
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers = []
        uv_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True


setup_logging()
log = structlog.get_logger()

REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Количество HTTP-запросов",
    ["method", "path", "status"],
)
REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Время обработки HTTP-запроса в секундах",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)


def connect(timeout: int = 5):
    return psycopg.connect(settings.database_url, connect_timeout=timeout)


@asynccontextmanager
async def lifespan(app: FastAPI):
    with connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "id SERIAL PRIMARY KEY, author TEXT, text TEXT)"
        )
    log.info("startup", app_env=settings.app_env)
    yield
    log.info("shutdown")


app = FastAPI(lifespan=lifespan)


class Message(BaseModel):
    author: str
    text: str


@app.middleware("http")
async def observe_requests(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)

    start = time.perf_counter()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        status = 500
        response = JSONResponse({"detail": "Internal Server Error"}, status_code=500)
        log.exception("unhandled_error", method=request.method, path=request.url.path)
    duration = time.perf_counter() - start

    route = request.scope.get("route")
    path = getattr(route, "path", None) or "unmatched"

    REQUESTS_TOTAL.labels(request.method, path, str(status)).inc()
    REQUEST_DURATION.labels(request.method, path).observe(duration)
    log.info(
        "request",
        method=request.method,
        path=request.url.path,
        status=status,
        duration_ms=round(duration * 1000, 2),
    )
    response.headers["x-request-id"] = request_id
    return response


@app.get("/")
def index():
    return {"message": settings.greeting}


@app.get("/health")
def health():
    """Liveness: процесс жив. Никаких обращений к базе."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: честно проверяем базу."""
    try:
        with connect(timeout=2) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        log.warning("readiness_failed", error=type(exc).__name__)
        return JSONResponse(
            {"status": "unavailable", "database": "down"}, status_code=503
        )
    return {"status": "ready", "database": "up"}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/messages")
def list_messages():
    with connect() as conn:
        rows = conn.execute(
            "SELECT author, text FROM messages ORDER BY id DESC"
        ).fetchall()
    return [{"author": author, "text": text} for author, text in rows]


@app.post("/messages")
def add_message(message: Message):
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (author, text) VALUES (%s, %s)",
            (message.author, message.text),
        )
    return {"ok": True}


class AlertItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None


class AlertmanagerPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    receiver: str | None = None
    status: str
    alerts: list[AlertItem] = Field(default_factory=list)
    commonLabels: dict[str, Any] = Field(default_factory=dict)


@app.post("/alerts/webhook")
def alerts_webhook(payload: AlertmanagerPayload):
    for alert in payload.alerts:
        log.info(
            "alert_received",
            alertname=alert.labels.get("alertname"),
            severity=alert.labels.get("severity"),
            status=alert.status,
            summary=alert.annotations.get("summary"),
            starts_at=alert.startsAt,
            ends_at=alert.endsAt,
            labels=alert.labels,
        )
    return {"received": len(payload.alerts)}
