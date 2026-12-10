"""FastAPI application factory."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.errors import AppError, too_many
from app.api.routes import router as api_router
from app.config import APP_NAME, APP_VERSION, get_settings
from app.database.session import dispose_engine, get_engine
from app.logging_config import configure_logging
from app.security.ratelimit import limiter
from app.services.maintenance import maintenance_loop
from app.websocket.hub import hub
from app.websocket.router import router as ws_router

log = logging.getLogger("collab")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    settings.validate_for_startup()
    get_engine()
    stop = asyncio.Event()
    task = asyncio.create_task(maintenance_loop(stop))
    log.info("%s %s started (environment=%s)", APP_NAME, APP_VERSION, settings.environment)
    try:
        yield
    finally:
        stop.set()
        await hub.shutdown()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        await dispose_engine()
        log.info("shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=APP_NAME,
        version=APP_VERSION,
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def general_rate_limit(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            ip = request.client.host if request.client else "unknown"
            wait = limiter.hit("api", ip, get_settings().rate_api_per_minute)
            if wait:
                err = too_many("Too many requests. Please slow down.", int(wait))
                return JSONResponse(status_code=err.status_code, content=err.to_dict(), headers=err.headers)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict(), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        errors = []
        for e in exc.errors():
            loc = ".".join(str(p) for p in e.get("loc", []) if p != "body")
            msg = str(e.get("msg", "invalid value"))
            if msg.startswith("Value error, "):
                msg = msg[len("Value error, "):]
            # Never echo submitted values (could include secrets).
            errors.append({"field": loc, "message": msg})
        first = errors[0] if errors else {"field": "", "message": "Invalid request"}
        message = f"{first['field']}: {first['message']}" if first["field"] else first["message"]
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "validation_error", "message": message, "details": {"errors": errors}}},
        )

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "server_error", "message": "Internal server error.", "details": {}}},
        )

    @app.get("/health/live", tags=["health"])
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def ready():
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
                await conn.execute(text("SELECT postgis_version()"))
                rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()
        except Exception as exc:
            log.warning("readiness check failed: %s", type(exc).__name__)
            return JSONResponse(status_code=503, content={"status": "unavailable", "database": "down"})
        return {"status": "ok", "database": "up", "schema_revision": rev, "realtime": hub.stats()}

    app.include_router(api_router)
    app.include_router(ws_router)
    return app


app = create_app()
