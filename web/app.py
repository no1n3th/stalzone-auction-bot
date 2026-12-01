"""FastAPI application factory: routers, health, metrics, SPA statics."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from web.routers import admin, auth, deals, feed, market
from web.schemas import HealthResponse

BASE_DIR = Path(__file__).resolve().parent.parent
SPA_DIR = BASE_DIR / "web" / "static" / "spa"


def create_app(container) -> FastAPI:  # type: ignore[no-untyped-def]
    app = FastAPI(
        title="Stalzone Bot",
        version="3.0.0",
        description="STALCRAFT: X auction monitor — scanner, analytics, trader cabinet",
    )
    app.state.container = container

    app.include_router(auth.router)
    app.include_router(deals.router)
    app.include_router(market.router)
    app.include_router(feed.router)
    app.include_router(admin.router)

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(status="ok")

    @app.get("/health/live", response_model=HealthResponse)
    async def health_live() -> HealthResponse:
        return HealthResponse(status="alive")

    @app.get("/metrics")
    async def metrics() -> PlainTextResponse:
        return PlainTextResponse(container.metrics.render().decode())

    if SPA_DIR.exists():
        app.mount(
            "/assets", StaticFiles(directory=SPA_DIR / "assets", check_dir=False), name="spa-assets"
        )

        @app.get("/", include_in_schema=False)
        async def spa_index() -> FileResponse:
            return FileResponse(SPA_DIR / "index.html")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa_fallback(full_path: str) -> FileResponse:
            # client-side routing fallback (API routes are registered above)
            candidate = SPA_DIR / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(SPA_DIR / "index.html")

    return app
