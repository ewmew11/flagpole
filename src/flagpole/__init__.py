"""flagpole: a small feature-flag service with an in-process Python SDK."""

from flagpole.evaluator import bucket, evaluate
from flagpole.models import Clause, EvaluationResult, FlagConfig, Op, Rule, User

__all__ = [
    "Clause",
    "EvaluationResult",
    "FlagConfig",
    "Op",
    "Rule",
    "User",
    "bucket",
    "evaluate",
]
