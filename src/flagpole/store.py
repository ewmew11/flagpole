"""Flag persistence. Every mutation writes an audit entry in the same transaction."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from flagpole.db import AuditEntry, Environment, Flag
from flagpole.models import FlagConfig, Rule
from flagpole.schemas import FlagCreate, FlagOut, FlagWrite


class FlagExistsError(Exception):
    pass


class VersionMismatchError(Exception):
    def __init__(self, current: int) -> None:
        super().__init__(f"flag is at version {current}")
        self.current = current


async def list_environments(session: AsyncSession) -> list[Environment]:
    return list(await session.scalars(select(Environment).order_by(Environment.id)))


async def get_environment(session: AsyncSession, key: str) -> Environment | None:
    return await session.scalar(select(Environment).where(Environment.key == key))


async def environment_for_sdk_key(session: AsyncSession, sdk_key: str) -> Environment | None:
    return await session.scalar(select(Environment).where(Environment.sdk_key == sdk_key))


async def list_flags(session: AsyncSession, env: Environment) -> list[Flag]:
    stmt = select(Flag).where(Flag.environment_id == env.id).order_by(Flag.key)
    return list(await session.scalars(stmt))


async def get_flag(session: AsyncSession, env: Environment, key: str) -> Flag | None:
    stmt = select(Flag).where(Flag.environment_id == env.id, Flag.key == key)
    return await session.scalar(stmt)


async def create_flag(
    session: AsyncSession, env: Environment, data: FlagCreate, actor: str
) -> Flag:
    if await get_flag(session, env, data.key) is not None:
        raise FlagExistsError(data.key)
    flag = Flag(environment_id=env.id, key=data.key, **_columns(data))
    session.add(flag)
    await session.flush()
    _audit(session, env, data.key, "create", actor, before=None, after=_snapshot(flag))
    return flag


async def update_flag(
    session: AsyncSession,
    env: Environment,
    flag: Flag,
    data: FlagWrite,
    actor: str,
    expected_version: int | None = None,
) -> Flag:
    if expected_version is not None and expected_version != flag.version:
        raise VersionMismatchError(flag.version)
    before = _snapshot(flag)
    columns = _columns(data)
    if all(before[name] == value for name, value in columns.items()):
        return flag  # no-op writes do not bump the version or the audit log
    for name, value in columns.items():
        setattr(flag, name, value)
    await session.flush()  # bumps flag.version; StaleDataError if another writer won
    _audit(session, env, flag.key, "update", actor, before, _snapshot(flag))
    return flag


async def delete_flag(
    session: AsyncSession,
    env: Environment,
    flag: Flag,
    actor: str,
    expected_version: int | None = None,
) -> None:
    if expected_version is not None and expected_version != flag.version:
        raise VersionMismatchError(flag.version)
    _audit(session, env, flag.key, "delete", actor, _snapshot(flag), None)
    await session.delete(flag)
    await session.flush()


async def audit_log(
    session: AsyncSession,
    env: Environment,
    flag_key: str | None,
    limit: int,
    before_id: int | None,
) -> list[AuditEntry]:
    stmt = select(AuditEntry).where(AuditEntry.environment_id == env.id)
    if flag_key is not None:
        stmt = stmt.where(AuditEntry.flag_key == flag_key)
    if before_id is not None:
        stmt = stmt.where(AuditEntry.id < before_id)
    stmt = stmt.order_by(AuditEntry.id.desc()).limit(limit)
    return list(await session.scalars(stmt))


def to_config(flag: Flag) -> FlagConfig:
    return FlagConfig(
        key=flag.key,
        enabled=flag.enabled,
        rules=[Rule.model_validate(r) for r in flag.rules],
        rollout_bp=flag.rollout_bp,
        version=flag.version,
    )


def to_out(flag: Flag, env: Environment) -> FlagOut:
    config = to_config(flag)
    return FlagOut(
        key=flag.key,
        environment=env.key,
        description=flag.description,
        enabled=config.enabled,
        rules=config.rules,
        rollout_bp=config.rollout_bp,
        version=flag.version,
        created_at=flag.created_at,
        updated_at=flag.updated_at,
    )


def _columns(data: FlagWrite) -> dict[str, Any]:
    return {
        "description": data.description,
        "enabled": data.enabled,
        "rules": [r.model_dump(mode="json") for r in data.rules],
        "rollout_bp": data.rollout_bp,
    }


def _snapshot(flag: Flag) -> dict[str, Any]:
    return {
        "description": flag.description,
        "enabled": flag.enabled,
        "rules": flag.rules,
        "rollout_bp": flag.rollout_bp,
        "version": flag.version,
    }


def _audit(
    session: AsyncSession,
    env: Environment,
    flag_key: str,
    action: Literal["create", "update", "delete"],
    actor: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    session.add(
        AuditEntry(
            environment_id=env.id,
            flag_key=flag_key,
            action=action,
            actor=actor,
            before=before,
            after=after,
        )
    )
