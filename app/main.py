# app/main.py
"""Веб-приложение, проверки состояния и границы HTTP."""

import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.application.source_ports import SourceAccessError
from app.application.supplier_connections import ConnectionSettingsError
from app.composition.container import Container
from app.domain.characteristics import dictionary
from app.infrastructure.database.connection import ping
from app.infrastructure.database.jobs import Conflict, NotFound
from app.infrastructure.messaging import check
from app.presentation import business_api, catalog_api, specification_pricing_api, term_api, web
from app.presentation.onec_contract import GUIDE, TAG, install_schema
from app.presentation.security import actor
from app.settings import Settings

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    container = Container(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            dictionary()
        except LookupError:
            await container.terms.pin()
        yield
        await container.engine.dispose()

    app = FastAPI(
        title="Контроль закупочных цен",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        openapi_tags=[{"name": TAG, "description": GUIDE}],
    )
    app.state.container = container
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value(),
        same_site="strict",
        max_age=8 * 3600,
        session_cookie="procurement_operator",
        https_only=settings.session_https_only,
    )
    app.mount("/static", StaticFiles(directory=web.WEB / "static"), name="static")
    app.include_router(catalog_api.router)
    app.include_router(term_api.router)
    app.include_router(business_api.router)
    app.include_router(specification_pricing_api.router)
    app.include_router(web.router)
    install_schema(app)

    @app.get("/docs", include_in_schema=False)
    async def swagger():
        return FileResponse(web.WEB / "static" / "onec" / "swagger.html", media_type="text/html")

    def pricing(request):
        return request.url.path.startswith("/api/v1/specification-pricing/")

    def failure(request, status, code, detail):
        data = {"detail": detail}
        if pricing(request):
            data["code"] = code
        return JSONResponse(data, status_code=status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if not pricing(request):
            return await http_exception_handler(request, exc)
        return failure(
            request,
            exc.status_code,
            {
                401: "unauthorized",
                403: "forbidden",
                404: "not_found",
                409: "conflict",
                410: "expired",
                413: "too_large",
                422: "validation",
                429: "rate_limit",
            }.get(exc.status_code, "unavailable"),
            exc.detail,
        )

    @app.middleware("http")
    async def headers(request: Request, call_next):
        content_length = request.headers.get("content-length", "")
        if content_length.isdigit() and int(content_length) > settings.upload_max_bytes + 1_048_576:
            return failure(request, 413, "too_large", "Превышен допустимый размер запроса")
        try:
            if container.terms.cached and not request.url.path.startswith(("/static/", "/health/")):
                await container.terms.pin()
            response = await call_next(request)
        except Exception as exc:
            if not pricing(request):
                raise
            logger.error("Внутренняя ошибка спецификации (%s)", type(exc).__name__)
            return failure(request, 500, "internal_error", "Ошибка сервиса цен")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path == "/docs":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'"
            )
        elif request.url.path not in {"/redoc", "/docs/oauth2-redirect"}:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
                + ("; img-src 'self' data:" if request.url.path == "/" else "")
            )
        return response

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound):
        return failure(request, 404, "not_found", str(exc))

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict):
        return failure(request, 409, "idempotency_conflict", str(exc))

    @app.exception_handler(IntegrityError)
    async def integrity(request: Request, exc: IntegrityError):
        return JSONResponse(
            {"detail": "Запись конфликтует с имеющимися данными или связями"}, status_code=409
        )

    @app.exception_handler(SourceAccessError)
    async def dependency_error(request: Request, exc: SourceAccessError):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(ConnectionSettingsError)
    async def connection_input_error(request: Request, exc: ConnectionSettingsError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        detail = [{key: failure[key] for key in ("loc", "msg", "type")} for failure in exc.errors()]
        return failure(request, 422, "validation", detail)

    @app.post("/api/v1/operator/logout", include_in_schema=False)
    async def logout(request: Request) -> dict:
        actor(request)
        request.session.clear()
        return {"status": "logged_out"}

    @app.get("/health/live")
    async def live() -> dict:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        for name, test in (("postgres", database_ready), ("rabbitmq", check)):
            try:
                if name == "postgres":
                    await test(container)
                else:
                    await test(settings, require_consumer=True)
            except Exception as error:
                logger.warning("Не готов %s (%s)", name, type(error).__name__)
                return JSONResponse({"status": "not_ready", "dependency": name}, status_code=503)
        return {"status": "ready"}

    return app


async def database_ready(container: Container) -> None:
    async with container.engine.connect() as conn:
        await ping(conn)


if __name__ == "__main__":
    configuration = Settings()
    uvicorn.run(
        create_app(configuration), host="0.0.0.0", port=configuration.api_port, proxy_headers=False
    )
