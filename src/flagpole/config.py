from __future__ import annotations

from functools import cached_property

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_ADMIN_KEY_LENGTH = 24


class Settings(BaseSettings):
    """Read from FLAGPOLE_* environment variables (or a local .env file)."""

    model_config = SettingsConfigDict(env_prefix="FLAGPOLE_", env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./flagpole.db"
    # Comma-separated "actor:key" pairs. The actor name is what the audit log records.
    admin_keys: SecretStr = Field(default=...)
    # Per-connection SSE buffer; a subscriber that falls this far behind is resynced.
    stream_queue_size: int = Field(default=256, ge=1)

    @field_validator("admin_keys")
    @classmethod
    def _validate_admin_keys(cls, value: SecretStr) -> SecretStr:
        parse_admin_keys(value.get_secret_value())
        return value

    @cached_property
    def admin_key_map(self) -> dict[str, str]:
        """Maps API key -> actor name."""
        return parse_admin_keys(self.admin_keys.get_secret_value())


def parse_admin_keys(raw: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    for entry in filter(None, (e.strip() for e in raw.split(","))):
        actor, sep, key = entry.partition(":")
        if not sep or not actor or not key:
            raise ValueError("admin_keys entries must look like 'actor:key'")
        if len(key) < MIN_ADMIN_KEY_LENGTH:
            raise ValueError(
                f"admin key for {actor!r} is shorter than {MIN_ADMIN_KEY_LENGTH} chars"
            )
        keys[key] = actor
    if not keys:
        raise ValueError("at least one admin key is required")
    return keys
