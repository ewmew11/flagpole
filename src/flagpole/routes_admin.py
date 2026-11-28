"""Admin API: flag CRUD and the audit log. Every route needs an admin key."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from flagpole import store
from flagpole.broker import FlagChange
from flagpole.db import Flag
from flagpole.deps import AdminActor, AdminEnvironment, Runtime, RuntimeDep, SessionDep, admin_actor
from flagpole.schemas import AuditOut, EnvironmentOut, FlagCreate, FlagOut, FlagWrite, Problem

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(admin_actor)],
    responses={401: {"model": Problem}},
)

IfMatch = Annotated[
    str | None,
    Header(description='Expected flag version, e.g. "3". Mismatch returns 412.'),
]


@router.get("/environments")
async def list_environments(session: SessionDep) -> list[EnvironmentOut]:
    envs = await store.list_environments(session)
    return [EnvironmentOut(key=e.key, name=e.name, sdk_key=e.sdk_key) for e in envs]


@router.get("/environments/{env_key}/flags")
async def list_flags(env: AdminEnvironment, session: SessionDep) -> list[FlagOut]:
    return [store.to_out(f, env) for f in await store.list_flags(session, env)]


@router.post(
    "/environments/{env_key}/flags",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": Problem}},
)
async def create_flag(
    body: FlagCreate,
    env: AdminEnvironment,
    session: SessionDep,
    runtime: RuntimeDep,
    actor: AdminActor,
    response: Response,
) -> FlagOut:
    try:
        flag = await store.create_flag(session, env, body, actor)
    except store.FlagExistsError:
        raise HTTPException(status.HTTP_409_CONFLICT, f"flag {body.key!r} already exists") from None
    out = store.to_out(flag, env)
    await _commit_and_publish(
        runtime, session, FlagChange(env.id, "flag_updated", flag.key, store.to_config(flag))
    )
    response.headers["ETag"] = _etag(out.version)
    return out


@router.get("/environments/{env_key}/flags/{flag_key}", responses={404: {"model": Problem}})
async def get_flag(
    flag_key: str, env: AdminEnvironment, session: SessionDep, response: Response
) -> FlagOut:
    flag = await _require_flag(session, env, flag_key)
    response.headers["ETag"] = _etag(flag.version)
    return store.to_out(flag, env)


@router.put(
    "/environments/{env_key}/flags/{flag_key}",
    responses={404: {"model": Problem}, 409: {"model": Problem}, 412: {"model": Problem}},
)
async def update_flag(
    flag_key: str,
    body: FlagWrite,
    env: AdminEnvironment,
    session: SessionDep,
    runtime: RuntimeDep,
    actor: AdminActor,
    response: Response,
    if_match: IfMatch = None,
) -> FlagOut:
    flag = await _require_flag(session, env, flag_key)
    try:
        await store.update_flag(session, env, flag, body, actor, _parse_if_match(if_match))
    except store.VersionMismatchError as exc:
        raise _precondition_failed(exc) from None
    out = store.to_out(flag, env)
    await _commit_and_publish(
        runtime, session, FlagChange(env.id, "flag_updated", flag.key, store.to_config(flag))
    )
    response.headers["ETag"] = _etag(out.version)
    return out


@router.delete(
    "/environments/{env_key}/flags/{flag_key}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"model": Problem}, 412: {"model": Problem}},
)
async def delete_flag(
    flag_key: str,
    env: AdminEnvironment,
    session: SessionDep,
    runtime: RuntimeDep,
    actor: AdminActor,
    if_match: IfMatch = None,
) -> None:
    flag = await _require_flag(session, env, flag_key)
    try:
        await store.delete_flag(session, env, flag, actor, _parse_if_match(if_match))
    except store.VersionMismatchError as exc:
        raise _precondition_failed(exc) from None
    await _commit_and_publish(runtime, session, FlagChange(env.id, "flag_deleted", flag_key))


@router.get("/environments/{env_key}/audit")
async def audit_log(
    env: AdminEnvironment,
    session: SessionDep,
    flag: Annotated[str | None, Query(description="Only entries for this flag key")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    before: Annotated[int | None, Query(description="Return entries with id < before")] = None,
) -> list[AuditOut]:
    entries = await store.audit_log(session, env, flag, limit, before)
    return [
        AuditOut(
            id=e.id,
            flag_key=e.flag_key,
            action=e.action,
            actor=e.actor,
            before=e.before,
            after=e.after,
            created_at=e.created_at,
        )
        for e in entries
    ]


async def _commit_and_publish(runtime: Runtime, session: SessionDep, change: FlagChange) -> None:
    # Commit and publish under one lock so subscribers see changes in commit order.
    async with runtime.broker.lock:
        await session.commit()
        runtime.broker.publish(change)


async def _require_flag(session: SessionDep, env: AdminEnvironment, key: str) -> Flag:
    flag = await store.get_flag(session, env, key)
    if flag is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"flag {key!r} not found")
    return flag


def _etag(version: int) -> str:
    return f'"{version}"'


def _parse_if_match(value: str | None) -> int | None:
    if value is None:
        return None
    raw = value.strip().removeprefix("W/").strip('"')
    if not raw.isdigit():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "If-Match must be a flag version")
    return int(raw)


def _precondition_failed(exc: store.VersionMismatchError) -> HTTPException:
    return HTTPException(
        status.HTTP_412_PRECONDITION_FAILED,
        f"version mismatch: flag is at version {exc.current}",
        headers={"ETag": _etag(exc.current)},
    )
