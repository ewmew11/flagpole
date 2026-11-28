from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import FastAPI

from flagpole.app import create_app
from flagpole.config import Settings
from flagpole.deps import Runtime

ROOT = Path(__file__).resolve().parent.parent
ADMIN_KEY = "test-admin-key-0123456789abcdef"
OTHER_ADMIN_KEY = "test-other-key-0123456789abcdef"


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logging"] = False
    return cfg


@pytest.fixture
async def database_url(tmp_path: Path) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'flagpole.db'}"
    # env.py calls asyncio.run(), so run it off the test's event loop.
    await asyncio.to_thread(command.upgrade, alembic_config(url), "head")
    return url


@pytest.fixture
async def app(database_url: str) -> AsyncIterator[FastAPI]:
    settings = Settings(
        database_url=database_url,
        admin_keys=f"mew:{ADMIN_KEY},deploy-bot:{OTHER_ADMIN_KEY}",
    )
    application = create_app(settings)
    yield application
    runtime: Runtime = application.state.runtime
    await runtime.engine.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_KEY}"}


@dataclass(frozen=True)
class SdkKeys:
    dev: str
    prod: str


@pytest.fixture
async def sdk_keys(client: httpx.AsyncClient, admin: dict[str, str]) -> SdkKeys:
    resp = await client.get("/admin/environments", headers=admin)
    keys = {e["key"]: e["sdk_key"] for e in resp.json()}
    return SdkKeys(dev=keys["dev"], prod=keys["prod"])


@pytest.fixture
async def live_server(app: FastAPI) -> AsyncIterator[str]:
    """Runs the app under uvicorn on a free port.

    httpx's ASGITransport buffers whole responses, so streaming (SSE) has to be
    tested over a real socket.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    async with asyncio.timeout(5):
        while not server.started:  # noqa: ASYNC110 - uvicorn only exposes a flag
            await asyncio.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task
    sock.close()
