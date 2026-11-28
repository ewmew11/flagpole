from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from flagpole.client import AuthenticationError, FlagpoleClient
from flagpole.models import User
from tests.conftest import SdkKeys

FLAGS = "/admin/environments/dev/flags"

ROLLOUT = {
    "key": "new-checkout",
    "enabled": True,
    "rules": [{"clauses": [{"attribute": "plan", "op": "in", "values": ["pro", "team"]}]}],
    "rollout_bp": 3000,
}


async def eventually(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_local_evaluation_matches_server(
    live_server: str, admin: dict[str, str], sdk_keys: SdkKeys
) -> None:
    async with httpx.AsyncClient(base_url=live_server) as http:
        await http.post(FLAGS, json=ROLLOUT, headers=admin)
        users = [
            User(key=f"user-{i}", attributes={"plan": ("pro", "free", "team")[i % 3]})
            for i in range(150)
        ]
        server = []
        for user in users:
            resp = await http.post(
                "/sdk/evaluate",
                json={"user": user.model_dump(), "flags": ["new-checkout"]},
                headers={"Authorization": f"Bearer {sdk_keys.dev}"},
            )
            server.append(resp.json()["results"]["new-checkout"])

    async with FlagpoleClient(live_server, sdk_keys.dev) as client:
        async with asyncio.timeout(5):
            await client.wait_until_ready()
        assert client.environment == "dev"
        local = [client.evaluate("new-checkout", u).model_dump() for u in users]
    assert local == server
    assert {r["reason"] for r in local} == {"rule_match", "fallthrough"}


async def test_client_follows_updates(
    live_server: str, admin: dict[str, str], sdk_keys: SdkKeys
) -> None:
    user = User(key="user-1", attributes={"plan": "free"})
    async with (
        httpx.AsyncClient(base_url=live_server) as http,
        FlagpoleClient(live_server, sdk_keys.dev) as client,
    ):
        async with asyncio.timeout(5):
            await client.wait_until_ready()
        assert client.flags() == {}
        assert client.is_enabled("new-checkout", user, default=True) is True

        await http.post(FLAGS, json={**ROLLOUT, "rollout_bp": 0}, headers=admin)
        await eventually(lambda: "new-checkout" in client.flags())
        assert client.is_enabled("new-checkout", user) is False

        body = {k: v for k, v in ROLLOUT.items() if k != "key"} | {"rollout_bp": 10_000}
        await http.put(f"{FLAGS}/new-checkout", json=body, headers=admin)
        await eventually(lambda: client.is_enabled("new-checkout", user))

        await http.delete(f"{FLAGS}/new-checkout", headers=admin)
        await eventually(lambda: client.flags() == {})


async def test_client_gives_up_on_rejected_key(live_server: str) -> None:
    async with FlagpoleClient(live_server, "sdk-dev-wrong") as client:
        with pytest.raises(AuthenticationError):
            async with asyncio.timeout(5):
                await client.wait_until_ready()
        assert not client.ready


async def test_client_retries_until_server_is_reachable(
    live_server: str, sdk_keys: SdkKeys
) -> None:
    attempts = 0
    real = httpx.AsyncHTTPTransport()

    class FlakyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise httpx.ConnectError("connection refused", request=request)
            return await real.handle_async_request(request)

        async def aclose(self) -> None:
            await real.aclose()

    async with FlagpoleClient(
        live_server, sdk_keys.dev, min_backoff=0.01, transport=FlakyTransport()
    ) as client:
        async with asyncio.timeout(5):
            await client.wait_until_ready()
    assert attempts == 3
