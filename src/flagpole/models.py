"""Flag configuration and evaluation types shared by the server and the SDK.

These models are the wire format: the server validates admin input with them,
stores them, streams them to SDKs, and both sides evaluate with the same code.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from flagpole.semver import Version

FLAG_KEY_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
FlagKey = Annotated[str, StringConstraints(pattern=FLAG_KEY_PATTERN)]

# Attribute values a user may carry. `bool` is listed first so pydantic does not
# coerce JSON `true` into the integer 1.
AttrValue = bool | int | float | str

# Rollouts are expressed in basis points: 0 = nobody, 10_000 = everybody.
BASIS_POINTS = 10_000
RolloutBp = Annotated[int, Field(ge=0, le=BASIS_POINTS)]

MAX_REGEX_LENGTH = 256


class Op(StrEnum):
    EQ = "eq"
    IN = "in"
    SEMVER_GTE = "semver_gte"
    REGEX = "regex"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Clause(_Model):
    """One attribute test. `attribute="key"` refers to the user key itself."""

    attribute: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    op: Op
    values: Annotated[list[AttrValue], Field(min_length=1, max_length=1000)]

    @model_validator(mode="after")
    def _check_values(self) -> Clause:
        if self.op is Op.IN:
            return self
        if len(self.values) != 1:
            raise ValueError(f"op {self.op.value!r} takes exactly one value")
        value = self.values[0]
        if self.op is Op.SEMVER_GTE:
            if not isinstance(value, str):
                raise ValueError("semver_gte value must be a string")
            Version.parse(value)
        elif self.op is Op.REGEX:
            if not isinstance(value, str):
                raise ValueError("regex value must be a string")
            if len(value) > MAX_REGEX_LENGTH:
                raise ValueError(f"regex longer than {MAX_REGEX_LENGTH} characters")
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"invalid regex: {exc}") from exc
        return self


class Rule(_Model):
    """All clauses must match. Matching users get `true` with `rollout_bp` probability."""

    clauses: Annotated[list[Clause], Field(min_length=1, max_length=50)]
    rollout_bp: RolloutBp = BASIS_POINTS


class FlagConfig(_Model):
    """Everything needed to evaluate a flag. Rules are checked in order; first match wins."""

    key: FlagKey
    enabled: bool = False
    rules: Annotated[list[Rule], Field(max_length=100)] = []
    rollout_bp: RolloutBp = 0
    version: int = 1


class User(_Model):
    key: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    attributes: dict[str, AttrValue] = {}


Reason = Literal["disabled", "rule_match", "fallthrough", "flag_not_found"]


class EvaluationResult(_Model):
    value: bool
    reason: Reason
    rule_index: int | None = None
    flag_version: int | None = None
