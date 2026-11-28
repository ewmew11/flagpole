"""Request/response bodies for the HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from flagpole.models import EvaluationResult, FlagConfig, FlagKey, RolloutBp, Rule, User


class FlagWrite(BaseModel):
    """Full replacement of a flag's mutable fields (PUT semantics)."""

    model_config = ConfigDict(extra="forbid")

    description: Annotated[str, Field(max_length=500)] = ""
    enabled: bool = False
    rules: Annotated[list[Rule], Field(max_length=100)] = []
    rollout_bp: RolloutBp = 0


class FlagCreate(FlagWrite):
    key: FlagKey


class FlagOut(BaseModel):
    key: str
    environment: str
    description: str
    enabled: bool
    rules: list[Rule]
    rollout_bp: int
    version: int
    created_at: datetime
    updated_at: datetime


class EnvironmentOut(BaseModel):
    key: str
    name: str
    sdk_key: str


class AuditOut(BaseModel):
    id: int
    flag_key: str
    action: str
    actor: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    created_at: datetime


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: User
    flags: Annotated[list[str] | None, Field(max_length=500)] = None


class EvaluateResponse(BaseModel):
    results: dict[str, EvaluationResult]


class Snapshot(BaseModel):
    environment: str
    flags: list[FlagConfig]


class Problem(BaseModel):
    detail: str
