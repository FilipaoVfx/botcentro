"""Servidor del monitor (127.0.0.1:8730). Token compartido por ?token= o cabecera x-dashboard-token,
igual que el dashboard de botRepos. Las rutas son relativas para servir detrás de /botcentro/."""

from __future__ import annotations

import hmac
import os
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from botcentro.monitor.metrics import collect

PAGE = Path(__file__).with_name("page.html")
CACHE_SECONDS = 4.0  # varias pestañas abiertas no multiplican las consultas


def create_monitor_app(token: str, dsn: str, *, collector=collect) -> FastAPI:  # noqa: ANN001
    if not token:
        raise RuntimeError("falta BOTCENTRO_MONITOR_TOKEN: el monitor se publica y no puede quedar abierto")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    cache: dict[int, tuple[float, dict[str, Any]]] = {}
    lock = threading.Lock()

    @app.middleware("http")
    async def gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path != "/healthz":
            given = request.query_params.get("token") or request.headers.get("x-dashboard-token") or ""
            if not hmac.compare_digest(given.encode(), token.encode()):
                return PlainTextResponse("unauthorized", status_code=401)
        response: Response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/healthz")
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/api/metrics")
    def metrics(days: int = 7) -> JSONResponse:
        with lock:
            hit = cache.get(days)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                data = hit[1]
            else:
                data = collector(dsn, days)
                cache[days] = (time.monotonic(), data)
        return JSONResponse(_jsonable(data))

    @app.get("/", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return HTMLResponse(PAGE.read_text(encoding="utf-8"))

    return app


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _from_env() -> FastAPI:
    return create_monitor_app(os.environ.get("BOTCENTRO_MONITOR_TOKEN", ""), os.environ["BOTCENTRO_DATABASE_ADMIN_URL"])


app = _from_env() if os.environ.get("BOTCENTRO_DATABASE_ADMIN_URL") else None
