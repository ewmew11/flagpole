"""Pure flag evaluation. No I/O; the server and the SDK both call `evaluate`."""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache

from flagpole.models import (
    BASIS_POINTS,
    AttrValue,
    Clause,
    EvaluationResult,
    FlagConfig,
    Op,
    User,
)
from flagpole.semver import Version


def bucket(flag_key: str, user_key: str) -> int:
    """Map (flag, user) to a stable bucket in [0, 10_000).

    SHA-1 is used for its distribution, not for security. Taking the top 64 bits
    and scaling with a multiply-shift avoids modulo bias. Because the bucket
    depends only on the two keys, it is stable across processes and restarts, and
    a user is "in" a rollout of p basis points iff bucket < p, so raising p never
    removes anyone.
    """
    digest = hashlib.sha1(f"{flag_key}\x00{user_key}".encode(), usedforsecurity=False).digest()
    return (int.from_bytes(digest[:8], "big") * BASIS_POINTS) >> 64


def in_rollout(flag_key: str, user_key: str, rollout_bp: int) -> bool:
    return bucket(flag_key, user_key) < rollout_bp


def evaluate(flag: FlagConfig | None, user: User) -> EvaluationResult:
    if flag is None:
        return EvaluationResult(value=False, reason="flag_not_found")
    if not flag.enabled:
        return EvaluationResult(value=False, reason="disabled", flag_version=flag.version)
    for index, rule in enumerate(flag.rules):
        if all(_clause_matches(c, user) for c in rule.clauses):
            return EvaluationResult(
                value=in_rollout(flag.key, user.key, rule.rollout_bp),
                reason="rule_match",
                rule_index=index,
                flag_version=flag.version,
            )
    return EvaluationResult(
        value=in_rollout(flag.key, user.key, flag.rollout_bp),
        reason="fallthrough",
        flag_version=flag.version,
    )


def _attribute(user: User, name: str) -> AttrValue | None:
    if name == "key":
        return user.key
    return user.attributes.get(name)


def _clause_matches(clause: Clause, user: User) -> bool:
    actual = _attribute(user, clause.attribute)
    if actual is None:
        return False
    match clause.op:
        case Op.EQ:
            return _same(actual, clause.values[0])
        case Op.IN:
            return any(_same(actual, v) for v in clause.values)
        case Op.SEMVER_GTE:
            if not isinstance(actual, str):
                return False
            try:
                return Version.parse(actual) >= Version.parse(str(clause.values[0]))
            except ValueError:
                return False
        case Op.REGEX:
            if not isinstance(actual, str):
                return False
            return _compile(str(clause.values[0])).search(actual) is not None


def _same(a: AttrValue, b: AttrValue) -> bool:
    """Equality without Python's bool/int conflation (True == 1) or str/number mixing."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    return a == b


@lru_cache(maxsize=1024)
def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)
