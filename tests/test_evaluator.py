from collections import Counter

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from flagpole.evaluator import bucket, evaluate, in_rollout
from flagpole.models import BASIS_POINTS, Clause, FlagConfig, User

keys = st.text(min_size=1, max_size=40)
flag_keys = st.from_regex(r"[a-z0-9][a-z0-9_.-]{0,30}", fullmatch=True)


def flag(**kwargs: object) -> FlagConfig:
    return FlagConfig.model_validate({"key": "new-checkout", "enabled": True, **kwargs})


def rule(
    op: str, attribute: str, values: list[object], rollout_bp: int = BASIS_POINTS
) -> dict[str, object]:
    return {
        "clauses": [{"attribute": attribute, "op": op, "values": values}],
        "rollout_bp": rollout_bp,
    }


def test_missing_flag_is_false() -> None:
    result = evaluate(None, User(key="u1"))
    assert (result.value, result.reason) == (False, "flag_not_found")


def test_disabled_flag_ignores_rules_and_rollout() -> None:
    f = flag(enabled=False, rollout_bp=BASIS_POINTS, rules=[rule("eq", "key", ["u1"])])
    result = evaluate(f, User(key="u1"))
    assert (result.value, result.reason) == (False, "disabled")


def test_fallthrough_full_rollout() -> None:
    result = evaluate(flag(rollout_bp=BASIS_POINTS), User(key="anyone"))
    assert (result.value, result.reason, result.rule_index) == (True, "fallthrough", None)


def test_first_matching_rule_wins() -> None:
    f = flag(
        rules=[
            rule("eq", "plan", ["free"], rollout_bp=0),
            rule("in", "country", ["TH", "VN"]),
        ]
    )
    th_free = evaluate(f, User(key="u", attributes={"plan": "free", "country": "TH"}))
    th_pro = evaluate(f, User(key="u", attributes={"plan": "pro", "country": "TH"}))
    us_pro = evaluate(f, User(key="u", attributes={"plan": "pro", "country": "US"}))
    assert (th_free.value, th_free.rule_index) == (False, 0)
    assert (th_pro.value, th_pro.rule_index) == (True, 1)
    assert (us_pro.value, us_pro.reason) == (False, "fallthrough")


def test_all_clauses_in_a_rule_must_match() -> None:
    f = flag(
        rules=[
            {
                "clauses": [
                    {"attribute": "country", "op": "eq", "values": ["TH"]},
                    {"attribute": "app_version", "op": "semver_gte", "values": ["2.0.0"]},
                ]
            }
        ]
    )
    assert evaluate(f, User(key="u", attributes={"country": "TH", "app_version": "2.1.0"})).value
    assert not evaluate(
        f, User(key="u", attributes={"country": "TH", "app_version": "1.9.9"})
    ).value
    assert not evaluate(f, User(key="u", attributes={"country": "TH"})).value


@pytest.mark.parametrize(
    ("clause", "attrs", "expected"),
    [
        (("eq", "beta", [True]), {"beta": True}, True),
        (("eq", "beta", [True]), {"beta": 1}, False),  # no bool/int conflation
        (("eq", "seats", [5]), {"seats": 5.0}, True),
        (("eq", "seats", [5]), {"seats": "5"}, False),
        (("in", "key", ["u1", "u2"]), {}, True),
        (("in", "country", ["TH"]), {}, False),  # missing attribute never matches
        (("semver_gte", "app_version", ["2.0.0"]), {"app_version": "2.0.0"}, True),
        (("semver_gte", "app_version", ["2.0.0"]), {"app_version": "2.0.0-rc.1"}, False),
        (("semver_gte", "app_version", ["2.0.0"]), {"app_version": "garbage"}, False),
        (("semver_gte", "app_version", ["2.0.0"]), {"app_version": 3}, False),
        (("regex", "email", [r"@example\.com$"]), {"email": "a@example.com"}, True),
        (("regex", "email", [r"@example\.com$"]), {"email": "a@example.com.evil"}, False),
    ],
)
def test_operators(
    clause: tuple[str, str, list[object]], attrs: dict[str, object], expected: bool
) -> None:
    op, attribute, values = clause
    f = flag(rules=[rule(op, attribute, values)])
    user = User.model_validate({"key": "u1", "attributes": attrs})
    assert evaluate(f, user).value is expected


@pytest.mark.parametrize(
    "bad_clause",
    [
        {"attribute": "a", "op": "eq", "values": ["x", "y"]},
        {"attribute": "a", "op": "in", "values": []},
        {"attribute": "a", "op": "semver_gte", "values": ["2.0"]},
        {"attribute": "a", "op": "regex", "values": ["(unclosed"]},
        {"attribute": "a", "op": "regex", "values": [5]},
        {"attribute": "a", "op": "contains", "values": ["x"]},
    ],
)
def test_invalid_clauses_are_rejected(bad_clause: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Clause.model_validate(bad_clause)


def test_bucket_is_pinned() -> None:
    # Changing the hash would silently reshuffle every live rollout, so pin it.
    assert [bucket("new-checkout", f"user-{i}") for i in range(3)] == [1954, 9579, 9130]


@given(flag_key=flag_keys, user_key=keys)
def test_bucket_in_range(flag_key: str, user_key: str) -> None:
    assert 0 <= bucket(flag_key, user_key) < BASIS_POINTS


@given(
    flag_key=flag_keys,
    user_keys=st.lists(keys, min_size=1, max_size=50, unique=True),
    a=st.integers(min_value=0, max_value=BASIS_POINTS),
    b=st.integers(min_value=0, max_value=BASIS_POINTS),
)
def test_rollout_increase_is_monotonic(flag_key: str, user_keys: list[str], a: int, b: int) -> None:
    low, high = sorted((a, b))
    f_low = FlagConfig(key=flag_key, enabled=True, rollout_bp=low)
    f_high = f_low.model_copy(update={"rollout_bp": high})
    on_low = {u for u in user_keys if evaluate(f_low, User(key=u)).value}
    on_high = {u for u in user_keys if evaluate(f_high, User(key=u)).value}
    assert on_low <= on_high


@settings(max_examples=25, deadline=None)
@given(flag_key=flag_keys)
def test_buckets_are_roughly_uniform(flag_key: str) -> None:
    n, deciles = 20_000, 10
    counts = Counter(bucket(flag_key, f"user-{i}") * deciles // BASIS_POINTS for i in range(n))
    expected = n / deciles
    # Each decile ~ Binomial(20000, 0.1): sd ~ 42, so +/-10% (200) is ~4.7 sd.
    assert set(counts) == set(range(deciles))
    assert all(abs(c - expected) < expected * 0.10 for c in counts.values()), counts


@settings(max_examples=25, deadline=None)
@given(flag_key=flag_keys, rollout_bp=st.integers(min_value=0, max_value=BASIS_POINTS))
def test_rollout_share_matches_percentage(flag_key: str, rollout_bp: int) -> None:
    n = 20_000
    hits = sum(in_rollout(flag_key, f"user-{i}", rollout_bp) for i in range(n))
    assert abs(hits / n - rollout_bp / BASIS_POINTS) < 0.02


def test_flags_bucket_independently() -> None:
    users = [f"user-{i}" for i in range(2_000)]
    a = {u for u in users if in_rollout("flag-a", u, 5_000)}
    b = {u for u in users if in_rollout("flag-b", u, 5_000)}
    # Independent 50% rollouts overlap on ~25% of users, not ~50%.
    assert 0.20 < len(a & b) / len(users) < 0.30


def test_rule_rollout_uses_same_bucket() -> None:
    f = flag(rules=[rule("eq", "country", ["TH"], rollout_bp=3_000)])
    for i in range(200):
        user = User(key=f"user-{i}", attributes={"country": "TH"})
        assert evaluate(f, user).value is (bucket(f.key, user.key) < 3_000)
