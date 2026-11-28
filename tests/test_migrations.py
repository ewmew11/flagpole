from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, inspect

from flagpole.db import Base, make_engine
from tests.conftest import alembic_config


async def test_migrations_match_models(database_url: str) -> None:
    def diff(conn: Connection) -> list[Any]:
        diffs: list[Any] = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        return diffs

    engine = make_engine(database_url)
    async with engine.connect() as conn:
        assert await conn.run_sync(diff) == []
    await engine.dispose()


async def test_downgrade_to_base(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'down.db'}"
    cfg = alembic_config(url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.downgrade, cfg, "base")

    engine = make_engine(url)
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
    await engine.dispose()
    assert tables == ["alembic_version"]
