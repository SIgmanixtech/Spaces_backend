"""FastAPI application factory."""

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.v1.router import admin_root, api_router, client_root
from app.core.config import Settings, get_settings
from app.core.errors import error_response, register_exception_handlers
from app.core.logging import configure_logging, request_id_ctx
from app.db.session import dispose_engine

API_V1_PREFIX = "/api/v1"
ADMIN_API_PREFIX = "/admin/api/v1"
CLIENT_API_PREFIX = "/client/api/v1"

logger = logging.getLogger("app.request")


MONTHLY_DRAFTS_EVERY_SECONDS = 6 * 60 * 60


async def monthly_drafts_timer() -> None:
    """Make the missing monthly invoice drafts now, then every few hours. Safe with
    several copies of the app running: a contract month is only ever drafted once."""
    from app.services.invoice_drafts import run_monthly_drafts

    log = logging.getLogger("app.invoices")
    while True:
        try:
            result = await asyncio.to_thread(run_monthly_drafts)
            log.info(
                "Monthly invoice drafts: %d made, %d already made, %d skipped",
                len(result.created),
                result.already_drafted,
                len(result.skipped),
            )
        except Exception:
            log.exception("Monthly invoice drafts failed; trying again later")
        await asyncio.sleep(MONTHLY_DRAFTS_EVERY_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    timer = (
        asyncio.create_task(monthly_drafts_timer())
        if get_settings().monthly_invoice_drafts_enabled
        else None
    )
    yield
    if timer is not None:
        timer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await timer
    dispose_engine()


def security_headers(settings: Settings) -> dict[str, str]:
    """For every response. The API only answers with data and files, so a browser never
    needs to run or frame anything from it. The documentation pages load their own
    scripts, so the strictest rule is left out while they are on."""
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    if not settings.show_api_docs:
        headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    if settings.is_production:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return headers


def create_app() -> FastAPI:
    # Raises ConfigurationError naming every missing/invalid setting.
    settings = get_settings()
    configure_logging(
        settings.log_level,
        settings.log_format or ("json" if settings.app_env == "production" else "text"),
    )

    app = FastAPI(
        title="SIGMANIX SPACES API",
        description="Property management backend (Phase 1: Property module).",
        version=__version__,
        openapi_url=f"{API_V1_PREFIX}/openapi.json" if settings.show_api_docs else None,
        docs_url="/docs" if settings.show_api_docs else None,
        redoc_url="/redoc" if settings.show_api_docs else None,
        lifespan=lifespan,
    )

    always = security_headers(settings)

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid.uuid4().hex
        token = request_id_ctx.set(request_id)
        started = time.perf_counter()
        try:
            try:
                response = await call_next(request)
            except Exception:
                # The traceback goes to the logs only; clients get a generic message.
                logger.exception("Unhandled error")
                response = error_response(500, "internal_error", "An unexpected error occurred.")
            response.headers["X-Request-ID"] = request_id
            for name, value in always.items():
                response.headers.setdefault(name, value)
            # Path only: query strings and headers may carry personal data or tokens.
            logger.info(
                "request",
                extra={
                    "context": {
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                },
            )
            return response
        finally:
            request_id_ctx.reset(token)

    # Added last so it wraps everything, including error responses.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Accept"],
        expose_headers=["X-Request-ID", "Retry-After"],
        max_age=600,
    )

    register_exception_handlers(app)
    app.include_router(admin_root, prefix=ADMIN_API_PREFIX)
    app.include_router(client_root, prefix=CLIENT_API_PREFIX)
    app.include_router(api_router, prefix=API_V1_PREFIX)
    return app


app = create_app()
