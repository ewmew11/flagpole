"""Runtime wiring and FastAPI dependencies."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from flagpole import store
from flagpole.broker import Broker
from flagpole.config import Settings
from flagpole.db import Environment


@dataclass(frozen=True)
class Runtime:
    settings: Settings
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    broker: Broker


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


async def get_session(runtime: RuntimeDep) -> AsyncIterator[AsyncSession]:
    async with runtime.sessionmaker() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]

_admin_bearer = HTTPBearer(auto_error=False, scheme_name="AdminKey", description="Admin API key")
_sdk_bearer = HTTPBearer(
    auto_error=False, scheme_name="SdkKey", description="Per-environment SDK key"
)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


def admin_actor(
    runtime: RuntimeDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_admin_bearer)],
) -> str:
    """Authenticates an admin key and returns the actor name it maps to."""
    if creds is None:
        raise _unauthorized("missing admin API key")
    presented = creds.credentials.encode()
    actor: str | None = None
    # Compare against every key so timing does not reveal which entry matched.
    for key, name in runtime.settings.admin_key_map.items():
        if hmac.compare_digest(key.encode(), presented):
            actor = name
    if actor is None:
        raise _unauthorized("invalid admin API key")
    return actor


AdminActor = Annotated[str, Depends(admin_actor)]


async def admin_environment(env_key: str, session: SessionDep) -> Environment:
    env = await store.get_environment(session, env_key)
    if env is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"environment {env_key!r} not found")
    return env


AdminEnvironment = Annotated[Environment, Depends(admin_environment)]


async def sdk_environment(
    runtime: RuntimeDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_sdk_bearer)],
) -> Environment:
    """Resolves the SDK key to its environment.

    Uses a short-lived session of its own rather than `SessionDep`, so a
    long-running SSE stream does not hold a database connection open.
    """
    if creds is None:
        raise _unauthorized("missing SDK key")
    async with runtime.sessionmaker() as session:
        env = await store.environment_for_sdk_key(session, creds.credentials)
    if env is None:
        raise _unauthorized("invalid SDK key")
    return env


SdkEnvironment = Annotated[Environment, Depends(sdk_environment)]
