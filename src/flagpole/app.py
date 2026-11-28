"""Application factory. Run with: uvicorn flagpole.app:create_app --factory"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm.exc import StaleDataError

from flagpole import routes_admin, routes_sdk
from flagpole.broker import Broker
from flagpole.config import Settings
from flagpole.db import make_engine, make_sessionmaker
from flagpole.deps import Runtime


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="flagpole", version=version("flagpole"), lifespan=lifespan)
    app.state.runtime = Runtime(
        settings=settings,
        engine=engine,
        sessionmaker=make_sessionmaker(engine),
        broker=Broker(settings.stream_queue_size),
    )
    app.include_router(routes_admin.router)
    app.include_router(routes_sdk.router)

    @app.exception_handler(StaleDataError)
    async def _lost_update(_: Request, __: StaleDataError) -> JSONResponse:
        # Two writers read the same version; the second UPDATE matched no row.
        return JSONResponse(
            {"detail": "flag was modified concurrently; reload and retry"},
            status_code=status.HTTP_409_CONFLICT,
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
