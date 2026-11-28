from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI

from flagpole.broker import RESYNC, Broker, FlagChange
from flagpole.deps import Runtime
from flagpole.models import FlagConfig
from flagpole.sse import SseDecoder, SseEvent
from tests.conftest import SdkKeys

FLAGS = "/admin/environments/dev/flags"


async def events(resp: httpx.Response) -> AsyncIterator[SseEvent]:
    decoder = SseDecoder()
    async for line in resp.aiter_lines():
        event = decoder.feed(line)
        if event is not None:
            yield event


async def next_event(stream: AsyncIterator[SseEvent]) -> tuple[str, Any]:
    async with asyncio.timeout(5):
        event = await anext(stream)
    return event.event, json.loads(event.data)


async def test_stream_pushes_snapshot_then_changes(
    live_server: str, admin: dict[str, str], sdk_keys: SdkKeys
) -> None:
    async with httpx.AsyncClient(base_url=live_server) as http:
        await http.post(FLAGS, json={"key": "existing", "enabled": True}, headers=admin)
        sdk = {"Authorization": f"Bearer {sdk_keys.dev}"}
        async with http.stream("GET", "/sdk/stream", headers=sdk) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            stream = events(resp)

            kind, data = await next_event(stream)
            assert kind == "snapshot"
            assert data["environment"] == "dev"
            assert [f["key"] for f in data["flags"]] == ["existing"]

            await http.post(FLAGS, json={"key": "new-flag", "rollout_bp": 100}, headers=admin)
            kind, data = await next_event(stream)
            assert kind == "flag_updated"
            assert FlagConfig.model_validate(data) == FlagConfig(
                key="new-flag", rollout_bp=100, version=1
            )

            await http.put(f"{FLAGS}/new-flag", json={"enabled": True}, headers=admin)
            kind, data = await next_event(stream)
            assert (kind, data["enabled"], data["version"]) == ("flag_updated", True, 2)

            # Changes in another environment are not delivered on this stream.
            await http.post(
                "/admin/environments/prod/flags", json={"key": "prod-only"}, headers=admin
            )
            await http.delete(f"{FLAGS}/new-flag", headers=admin)
            kind, data = await next_event(stream)
            assert (kind, data) == ("flag_deleted", {"key": "new-flag"})


async def test_stream_rejects_bad_key(live_server: str) -> None:
    async with httpx.AsyncClient(base_url=live_server) as http:
        resp = await http.get("/sdk/stream", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 401


async def test_disconnect_unsubscribes(live_server: str, app: FastAPI, sdk_keys: SdkKeys) -> None:
    runtime: Runtime = app.state.runtime
    sdk = {"Authorization": f"Bearer {sdk_keys.dev}"}
    async with (
        httpx.AsyncClient(base_url=live_server) as http,
        http.stream("GET", "/sdk/stream", headers=sdk) as resp,
    ):
        await next_event(events(resp))
        assert runtime.broker.subscriber_count(1) == 1
    async with asyncio.timeout(5):
        while runtime.broker.subscriber_count(1):  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_slow_subscriber_is_resynced_not_blocked() -> None:
    broker = Broker(queue_size=2)
    async with broker.subscribe(1) as slow, broker.subscribe(1) as fast:
        for i in range(3):
            change = FlagChange(1, "flag_updated", f"f{i}", FlagConfig(key=f"f{i}"))
            broker.publish(change)
            assert isinstance(await fast.get(), FlagChange)
        # The slow reader's backlog was dropped and replaced by a resync marker.
        assert await slow.get() is RESYNC
        broker.publish(FlagChange(1, "flag_deleted", "f0"))
        after = await slow.get()
        assert isinstance(after, FlagChange)
        assert after.kind == "flag_deleted"
    assert broker.subscriber_count(1) == 0


def test_sse_decoder() -> None:
    decoder = SseDecoder()
    lines = [
        ": ping",
        "",
        "event: snapshot",
        "id: 7",
        'data: {"a":',
        "data: 1}",
        "",
        "data:no-space",
        "retry: 100",
        "",
    ]
    out = [e for line in lines if (e := decoder.feed(line)) is not None]
    assert out == [
        SseEvent(event="snapshot", data='{"a":\n1}', id="7"),
        SseEvent(event="message", data="no-space", id="7"),
    ]
