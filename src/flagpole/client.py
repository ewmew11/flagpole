"""In-process SDK: keeps a local copy of an environment's flags, pushed over SSE.

    async with FlagpoleClient("http://localhost:8000", sdk_key) as flags:
        async with asyncio.timeout(10):
            await flags.wait_until_ready()
        if flags.is_enabled("new-checkout", User(key="user-42", attributes={"plan": "pro"})):
            ...

Evaluation is local and synchronous (a dict lookup plus `flagpole.evaluate`), so
it is safe to call on every request. The background task reconnects with
jittered exponential backoff and replaces the cache on each `snapshot` event.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import AsyncIterator
from types import TracebackType
from typing import Any, Self

import httpx

from flagpole.evaluator import evaluate
from flagpole.models import EvaluationResult, FlagConfig, User
from flagpole.schemas import Snapshot
from flagpole.sse import SseDecoder, SseEvent

log = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """The server rejected the SDK key. The client stops instead of retrying."""


class FlagpoleClient:
    def __init__(
        self,
        base_url: str,
        sdk_key: str,
        *,
        min_backoff: float = 0.5,
        max_backoff: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # The server sends a keep-alive comment every 15s, so a 45s read timeout
        # means "connection silently died", not "no flag changes lately".
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {sdk_key}", "Accept": "text/event-stream"},
            timeout=httpx.Timeout(10.0, read=45.0),
            transport=transport,
        )
        self._flags: dict[str, FlagConfig] = {}
        self._ready = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self.environment: str | None = None
        self.error: Exception | None = None

    async def __aenter__(self) -> Self:
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="flagpole-stream")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._http.aclose()

    async def wait_until_ready(self) -> None:
        """Waits for the first snapshot. Bound it with `asyncio.timeout(...)`.

        Raises AuthenticationError if the server rejects the SDK key.
        """
        if self._task is None:
            raise RuntimeError("client not started")
        ready = asyncio.create_task(self._ready.wait())
        waiters: list[asyncio.Future[Any]] = [ready, self._task]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
        if not self._ready.is_set():
            raise self.error or RuntimeError("flag stream stopped before it was ready")

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def flags(self) -> dict[str, FlagConfig]:
        return dict(self._flags)

    def evaluate(self, flag_key: str, user: User) -> EvaluationResult:
        return evaluate(self._flags.get(flag_key), user)

    def is_enabled(self, flag_key: str, user: User, *, default: bool = False) -> bool:
        """Evaluates locally. Returns `default` if the flag is unknown (or not loaded yet)."""
        flag = self._flags.get(flag_key)
        return default if flag is None else evaluate(flag, user).value

    async def _run(self) -> None:
        attempt = 0
        while True:
            try:
                async for event in self._events():
                    if self._apply(event):
                        attempt = 0
            except AuthenticationError as exc:
                self.error = exc
                log.error("flagpole: %s; giving up", exc)
                return
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("flagpole: stream error: %r", exc)
            # Full jitter, so a fleet of SDKs does not reconnect in lockstep.
            delay = min(self._max_backoff, self._min_backoff * 2**attempt)
            attempt += 1
            await asyncio.sleep(random.uniform(0, delay))  # noqa: S311

    async def _events(self) -> AsyncIterator[SseEvent]:
        async with self._http.stream("GET", "/sdk/stream") as resp:
            if resp.status_code in (401, 403):
                raise AuthenticationError(f"SDK key rejected (HTTP {resp.status_code})")
            resp.raise_for_status()
            decoder = SseDecoder()
            async for line in resp.aiter_lines():
                event = decoder.feed(line)
                if event is not None:
                    yield event

    def _apply(self, event: SseEvent) -> bool:
        """Applies one event to the cache. Returns True for a full snapshot."""
        match event.event:
            case "snapshot":
                snap = Snapshot.model_validate_json(event.data)
                self._flags = {f.key: f for f in snap.flags}
                self.environment = snap.environment
                self._ready.set()
                return True
            case "flag_updated":
                flag = FlagConfig.model_validate_json(event.data)
                self._flags = {**self._flags, flag.key: flag}
            case "flag_deleted":
                key = json.loads(event.data)["key"]
                self._flags = {k: v for k, v in self._flags.items() if k != key}
            case _:
                log.debug("flagpole: ignoring unknown event %r", event.event)
        return False
