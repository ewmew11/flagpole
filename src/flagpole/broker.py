"""In-process fan-out of flag changes to SSE subscribers.

Ordering: writers hold `Broker.lock` across commit + publish, and stream
handlers hold it while they subscribe and read their snapshot. So a subscriber
sees exactly the changes committed after its snapshot, in commit order. SQLite
allows one writer at a time anyway, so the lock costs no write throughput.

This only works within one process. Running several workers would need an
external channel (Redis pub/sub, Postgres LISTEN/NOTIFY, or tailing the audit
log); see the README.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from flagpole.models import FlagConfig


@dataclass(frozen=True, slots=True)
class FlagChange:
    environment_id: int
    kind: Literal["flag_updated", "flag_deleted"]
    key: str
    flag: FlagConfig | None = None


class Resync:
    """Queued in place of events when a subscriber overflowed its buffer."""


RESYNC = Resync()


class Subscription:
    def __init__(self, maxsize: int) -> None:
        self._queue: asyncio.Queue[FlagChange | Resync] = asyncio.Queue(maxsize)
        self._lagged = False

    def offer(self, change: FlagChange) -> None:
        if self._lagged:
            return
        try:
            self._queue.put_nowait(change)
        except asyncio.QueueFull:
            # Drop the backlog; the reader will send a fresh snapshot instead.
            self._lagged = True
            while not self._queue.empty():
                self._queue.get_nowait()
            self._queue.put_nowait(RESYNC)

    def drain(self) -> None:
        """Discard queued items. Call under `Broker.lock` right before re-reading state."""
        while not self._queue.empty():
            self._queue.get_nowait()
        self._lagged = False

    async def get(self) -> FlagChange | Resync:
        item = await self._queue.get()
        if isinstance(item, Resync):
            self._lagged = False
        return item


class Broker:
    def __init__(self, queue_size: int = 256) -> None:
        self.lock = asyncio.Lock()
        self._queue_size = queue_size
        self._subscribers: defaultdict[int, set[Subscription]] = defaultdict(set)

    def publish(self, change: FlagChange) -> None:
        for sub in self._subscribers.get(change.environment_id, ()):
            sub.offer(change)

    @asynccontextmanager
    async def subscribe(self, environment_id: int) -> AsyncIterator[Subscription]:
        sub = Subscription(self._queue_size)
        self._subscribers[environment_id].add(sub)
        try:
            yield sub
        finally:
            subs = self._subscribers[environment_id]
            subs.discard(sub)
            if not subs:
                del self._subscribers[environment_id]

    def subscriber_count(self, environment_id: int) -> int:
        return len(self._subscribers.get(environment_id, ()))
