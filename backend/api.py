from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from turnstile_core.config import get_settings
from turnstile_core.domain.directory import DirectoryError
from turnstile_core.security import CredentialCipher
from turnstile_core.services.directory_catalog import directory_store

from .data_sources.github_copilot.router import router as github_copilot_router
from .http.application_access import router as application_access_router
from .http.assistant import router as assistant_router
from .http.assistant import title_router as assistant_title_router
from .http.authentication import get_entra_verifier as _get_entra_verifier
from .http.authentication import router as authentication_router
from .http.budgets import router as budgets_router
from .http.client_downloads import router as client_downloads_router
from .http.client_user import close_client_store, create_client_runtime_http
from .http.client_user import router as client_user_router
from .http.dependencies import get_repository
from .http.directory_sync import router as directory_sync_router
from .http.governance import router as governance_router
from .http.invitations import router as invitations_router
from .http.model_platform import (
    gateway_compat_router as model_platform_gateway_compat_router,
)
from .http.model_platform import (
    protected_router as model_platform_protected_router,
)
from .http.model_platform import (
    publication_router as model_platform_publication_router,
)
from .http.model_router import router as model_router_router
from .http.observability import router as observability_router
from .http.organization_management import router as organization_management_router
from .http.permission_management import router as permission_management_router
from .http.private_routes import PrivateRouteBodyLimit
from .http.service_dependencies import application_access_service as _application_access_service
from .http.service_dependencies import assistant_service as _assistant_service
from .http.service_dependencies import control_plane_service as _control_plane_service
from .http.service_dependencies import runtime_service as _runtime_service
from .http.session import require_allowed_write_origin, require_authenticated_session
from .http.static_files import validate_production_web_dist, web_application_file
from .http.user_settings import UserSettingsBodyLimit
from .http.user_settings import router as user_settings_router
from .services.publisher_delivery import publisher_delivery

logger = logging.getLogger(__name__)
# Lets deployment checks tell a restarted API process from the one it replaced.
_INSTANCE_ID = uuid4().hex

assistant_service = _assistant_service
application_access_service = _application_access_service
control_plane_service = _control_plane_service
get_entra_verifier = _get_entra_verifier
runtime_service = _runtime_service


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    # Fail fast on misconfiguration. Without this, a deployment missing
    # CREDENTIAL_ENCRYPTION_KEY starts healthy and only breaks on the first
    # request that touches the model registry, surfacing as an opaque 500.
    settings = get_settings()
    validate_production_web_dist(settings)
    get_repository()
    if settings.production:
        CredentialCipher.from_settings(settings)
    if settings.directory_source == "database":
        if not settings.database_url:
            raise RuntimeError("Database directory requires DATABASE_URL")
        store = directory_store(settings.database_url)
        store.state()
        if settings.directory_empty_initialization_allowed:
            store.initialize_empty()
        store.require_ready()
    upstream = create_client_runtime_http()
    application.state.client_runtime_http = upstream
    try:
        async with publisher_delivery(settings):
            yield
    finally:
        try:
            await upstream.aclose()
        finally:
            del application.state.client_runtime_http
            close_client_store()


app = FastAPI(title="Token Observability API", version="0.1.0", lifespan=lifespan)
app.add_middleware(UserSettingsBodyLimit)
app.add_middleware(
    PrivateRouteBodyLimit,
    path_prefix="/api/v1/organization-management/",
    max_body_bytes=256 * 1024,
)
app.add_middleware(
    PrivateRouteBodyLimit,
    path_prefix="/api/v1/client-auth/",
    max_body_bytes=16 * 1024,
)


@app.exception_handler(RequestValidationError)
async def private_validation_errors(request: Request, error: RequestValidationError) -> Response:
    if request.url.path.startswith(
        (
            "/api/v1/user-settings/",
            "/api/v1/auth/",
            "/api/v1/organization-management/",
            "/api/v1/client-downloads/",
            "/api/v1/client-auth/",
            "/api/v1/client-runtime/",
        )
    ):
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
                    for item in error.errors()
                ]
            },
            headers={"Cache-Control": "no-store"},
        )
    return await request_validation_exception_handler(request, error)


@app.exception_handler(DirectoryError)
async def directory_errors(request: Request, error: DirectoryError) -> Response:
    del request
    return JSONResponse(
        status_code=error.status,
        content={"detail": str(error), "code": error.code},
        headers={"Cache-Control": "no-store"},
    )


protected = APIRouter(
    dependencies=[
        Depends(require_authenticated_session),
        Depends(require_allowed_write_origin),
    ]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "Authorization",
        "Idempotency-Key",
        "Ocp-Apim-Subscription-Key",
        "api-key",
        "x-interaction-id",
        "x-session-id",
        "x-initiator",
        "x-turn-index",
        "x-task-type",
        "x-session-ttl-seconds",
    ],
)


@app.get("/health")
def health(response: Response) -> dict[str, str]:
    response.headers["X-Turnstile-Instance"] = _INSTANCE_ID
    return {"status": "ok"}


protected.routes.extend(assistant_router.routes)
protected.routes.extend(governance_router.routes)
protected.routes.extend(model_router_router.routes)
protected.routes.extend(budgets_router.routes)
protected.routes.extend(model_platform_protected_router.routes)
protected.routes.extend(observability_router.routes)
protected.routes.extend(application_access_router.routes)
app.include_router(protected)
app.include_router(model_platform_gateway_compat_router)
app.include_router(assistant_title_router)
app.include_router(model_platform_publication_router)
app.include_router(github_copilot_router)
app.include_router(authentication_router)
app.include_router(invitations_router)
app.add_middleware(
    PrivateRouteBodyLimit, path_prefix="/api/v1/auth/registration", max_body_bytes=8192,
)
app.include_router(user_settings_router)
app.include_router(client_downloads_router)
app.include_router(client_user_router)
app.add_middleware(
    PrivateRouteBodyLimit, path_prefix="/api/v1/client-downloads", max_body_bytes=8192,
)
app.include_router(organization_management_router)
app.include_router(directory_sync_router)
app.include_router(permission_management_router)
app.add_middleware(
    PrivateRouteBodyLimit, path_prefix="/api/v1/permission-management", max_body_bytes=65536,
)


# Registered after every real API route and before the single-page-application
# fallback below, so a typo in an /api path always answers JSON. This must not be
# folded into the fallback: that one only exists once the frontend has been
# built, which would make the guarantee depend on a build artifact being present.
@app.get("/api/{unknown_path:path}", include_in_schema=False)
def unknown_api_route(unknown_path: str) -> None:
    raise HTTPException(status_code=404, detail="API route not found")


web_dist = get_settings().web_dist_dir
if web_dist.is_dir():
    assets_dir = web_dist / "assets"
    if assets_dir.is_dir():
        app.mount(
            "/assets",
            GZipMiddleware(StaticFiles(directory=assets_dir), minimum_size=1024, compresslevel=6),
            name="web-assets",
        )

    @app.get("/{client_path:path}", include_in_schema=False)
    def web_application(client_path: str) -> FileResponse:
        return web_application_file(web_dist, client_path)
