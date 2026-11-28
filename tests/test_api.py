from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.conftest import OTHER_ADMIN_KEY, SdkKeys

FLAGS = "/admin/environments/dev/flags"

CHECKOUT: dict[str, Any] = {
    "key": "new-checkout",
    "description": "Rewritten checkout flow",
    "enabled": True,
    "rules": [
        {"clauses": [{"attribute": "email", "op": "regex", "values": ["@flagpole\\.dev$"]}]},
        {
            "clauses": [{"attribute": "app_version", "op": "semver_gte", "values": ["3.0.0"]}],
            "rollout_bp": 5000,
        },
    ],
    "rollout_bp": 0,
}


def sdk(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def create(client: httpx.AsyncClient, admin: dict[str, str], **overrides: Any) -> Any:
    resp = await client.post(FLAGS, json={**CHECKOUT, **overrides}, headers=admin)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin/environments"),
        ("GET", FLAGS),
        ("POST", FLAGS),
        ("PUT", f"{FLAGS}/x"),
        ("DELETE", f"{FLAGS}/x"),
        ("GET", "/admin/environments/dev/audit"),
    ],
)
@pytest.mark.parametrize(
    "auth", [None, "Bearer wrong-key-wrong-key-wrong-key", "Basic Zm9vOmJhcg=="]
)
async def test_admin_routes_require_admin_key(
    client: httpx.AsyncClient, method: str, path: str, auth: str | None
) -> None:
    headers = {"Authorization": auth} if auth else {}
    resp = await client.request(method, path, headers=headers, json={})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_sdk_key_is_not_an_admin_key(client: httpx.AsyncClient, sdk_keys: SdkKeys) -> None:
    resp = await client.get("/admin/environments", headers=sdk(sdk_keys.prod))
    assert resp.status_code == 401


async def test_environments_are_seeded(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    resp = await client.get("/admin/environments", headers=admin)
    assert [e["key"] for e in resp.json()] == ["dev", "prod"]
    assert all(e["sdk_key"].startswith(f"sdk-{e['key']}-") for e in resp.json())


async def test_flag_crud_roundtrip(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    created = await create(client, admin)
    assert created["version"] == 1
    assert created["environment"] == "dev"
    assert created["rules"][1]["rollout_bp"] == 5000
    assert created["rules"][0]["rollout_bp"] == 10_000  # default: everyone who matches

    resp = await client.get(f"{FLAGS}/new-checkout", headers=admin)
    assert resp.status_code == 200
    assert resp.headers["etag"] == '"1"'
    assert resp.json() == created

    update = {**CHECKOUT, "rollout_bp": 2500}
    del update["key"]
    resp = await client.put(f"{FLAGS}/new-checkout", json=update, headers=admin)
    assert resp.status_code == 200
    assert resp.json()["version"] == 2
    assert resp.json()["rollout_bp"] == 2500
    assert resp.json()["updated_at"] >= created["updated_at"]

    resp = await client.get(FLAGS, headers=admin)
    assert [f["key"] for f in resp.json()] == ["new-checkout"]

    resp = await client.delete(f"{FLAGS}/new-checkout", headers=admin)
    assert resp.status_code == 204
    resp = await client.get(f"{FLAGS}/new-checkout", headers=admin)
    assert resp.status_code == 404


async def test_environments_are_isolated(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    await create(client, admin)
    resp = await client.get("/admin/environments/prod/flags", headers=admin)
    assert resp.json() == []
    resp = await client.get("/admin/environments/staging/flags", headers=admin)
    assert resp.status_code == 404


async def test_duplicate_key_conflicts(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    await create(client, admin)
    resp = await client.post(FLAGS, json=CHECKOUT, headers=admin)
    assert resp.status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {**CHECKOUT, "key": "Has Spaces"},
        {**CHECKOUT, "rollout_bp": 10_001},
        {**CHECKOUT, "rules": [{"clauses": [{"attribute": "a", "op": "regex", "values": ["("]}]}]},
        {**CHECKOUT, "rules": [{"clauses": []}]},
        {**CHECKOUT, "unknown_field": True},
    ],
)
async def test_invalid_flags_are_rejected(
    client: httpx.AsyncClient, admin: dict[str, str], body: dict[str, Any]
) -> None:
    resp = await client.post(FLAGS, json=body, headers=admin)
    assert resp.status_code == 422


async def test_if_match_prevents_lost_updates(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    await create(client, admin)
    body = {"enabled": False}
    resp = await client.put(
        f"{FLAGS}/new-checkout", json=body, headers={**admin, "If-Match": '"1"'}
    )
    assert resp.status_code == 200
    assert resp.headers["etag"] == '"2"'

    # A second writer still holding version 1 is refused and told the current version.
    resp = await client.put(
        f"{FLAGS}/new-checkout", json={"enabled": True}, headers={**admin, "If-Match": '"1"'}
    )
    assert resp.status_code == 412
    assert resp.headers["etag"] == '"2"'

    resp = await client.delete(f"{FLAGS}/new-checkout", headers={**admin, "If-Match": '"1"'})
    assert resp.status_code == 412
    resp = await client.put(f"{FLAGS}/new-checkout", json=body, headers={**admin, "If-Match": "x"})
    assert resp.status_code == 400


async def test_noop_update_keeps_version_and_audit(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    created = await create(client, admin)
    body = {k: v for k, v in CHECKOUT.items() if k != "key"}
    resp = await client.put(f"{FLAGS}/new-checkout", json=body, headers=admin)
    assert resp.json()["version"] == created["version"]
    resp = await client.get("/admin/environments/dev/audit", headers=admin)
    assert [e["action"] for e in resp.json()] == ["create"]


async def test_audit_log_records_actor_and_diff(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    await create(client, admin)
    bot = {"Authorization": f"Bearer {OTHER_ADMIN_KEY}"}
    await client.put(f"{FLAGS}/new-checkout", json={"enabled": False}, headers=bot)
    await client.delete(f"{FLAGS}/new-checkout", headers=admin)
    await create(client, admin, key="other-flag")

    resp = await client.get(
        "/admin/environments/dev/audit", params={"flag": "new-checkout"}, headers=admin
    )
    entries = resp.json()
    assert [(e["action"], e["actor"]) for e in entries] == [
        ("delete", "mew"),
        ("update", "deploy-bot"),
        ("create", "mew"),
    ]
    delete, update, create_ = entries
    assert create_["before"] is None
    assert create_["after"]["enabled"] is True
    assert update["before"]["enabled"] is True
    assert update["after"]["enabled"] is False
    assert update["after"]["version"] == 2
    assert delete["after"] is None

    # Pagination walks backwards by id.
    resp = await client.get(
        "/admin/environments/dev/audit",
        params={"limit": 2, "before": entries[0]["id"]},
        headers=admin,
    )
    assert [e["action"] for e in resp.json()] == ["update", "create"]
    resp = await client.get("/admin/environments/prod/audit", headers=admin)
    assert resp.json() == []


async def test_sdk_routes_require_sdk_key(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    assert (await client.get("/sdk/flags")).status_code == 401
    assert (await client.get("/sdk/flags", headers=sdk("sdk-dev-nope"))).status_code == 401
    # An admin key is not an SDK key either.
    assert (await client.get("/sdk/flags", headers=admin)).status_code == 401


async def test_sdk_key_scopes_environment(
    client: httpx.AsyncClient, admin: dict[str, str], sdk_keys: SdkKeys
) -> None:
    await create(client, admin)
    dev = (await client.get("/sdk/flags", headers=sdk(sdk_keys.dev))).json()
    prod = (await client.get("/sdk/flags", headers=sdk(sdk_keys.prod))).json()
    assert dev["environment"] == "dev"
    assert [f["key"] for f in dev["flags"]] == ["new-checkout"]
    assert prod == {"environment": "prod", "flags": []}


async def test_evaluate(
    client: httpx.AsyncClient, admin: dict[str, str], sdk_keys: SdkKeys
) -> None:
    await create(client, admin)
    await create(client, admin, key="dark-mode", enabled=False, rules=[])

    async def evaluate(user: dict[str, Any], flags: list[str] | None = None) -> Any:
        body: dict[str, Any] = {"user": user}
        if flags is not None:
            body["flags"] = flags
        resp = await client.post("/sdk/evaluate", json=body, headers=sdk(sdk_keys.dev))
        assert resp.status_code == 200, resp.text
        return resp.json()["results"]

    staff = await evaluate({"key": "u1", "attributes": {"email": "mew@flagpole.dev"}})
    assert staff["new-checkout"] == {
        "value": True,
        "reason": "rule_match",
        "rule_index": 0,
        "flag_version": 1,
    }
    assert staff["dark-mode"]["reason"] == "disabled"

    other = await evaluate({"key": "u2", "attributes": {"email": "x@example.com"}})
    assert other["new-checkout"]["reason"] == "fallthrough"
    assert other["new-checkout"]["value"] is False

    only = await evaluate({"key": "u1"}, flags=["new-checkout", "missing"])
    assert set(only) == {"new-checkout", "missing"}
    assert only["missing"]["reason"] == "flag_not_found"


async def test_openapi_documents_both_auth_schemes(client: httpx.AsyncClient) -> None:
    schema = (await client.get("/openapi.json")).json()
    assert set(schema["components"]["securitySchemes"]) == {"AdminKey", "SdkKey"}
