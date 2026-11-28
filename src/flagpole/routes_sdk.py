"""SDK-facing API: snapshot, server-side evaluation, and the SSE update stream."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter
from fastapi.sse import EventSourceResponse, ServerSentEvent

from flagpole import store
from flagpole.broker import Resync
from flagpole.db import Environment
from flagpole.deps import Runtime, RuntimeDep, SdkEnvironment
from flagpole.evaluator import evaluate
from flagpole.schemas import EvaluateRequest, EvaluateResponse, Problem, Snapshot

router = APIRouter(prefix="/sdk", tags=["sdk"], responses={401: {"model": Problem}})


@router.get("/flags")
async def snapshot(env: SdkEnvironment, runtime: RuntimeDep) -> Snapshot:
    return await _load_snapshot(runtime, env)


@router.post("/evaluate")
async def evaluate_flags(
    body: EvaluateRequest, env: SdkEnvironment, runtime: RuntimeDep
) -> EvaluateResponse:
    flags = {f.key: f for f in (await _load_snapshot(runtime, env)).flags}
    keys = body.flags if body.flags is not None else sorted(flags)
    return EvaluateResponse(results={k: evaluate(flags.get(k), body.user) for k in keys})


@router.get("/stream", response_class=EventSourceResponse)
async def stream(env: SdkEnvironment, runtime: RuntimeDep) -> AsyncIterator[ServerSentEvent]:
    """Pushes a `snapshot` event, then `flag_updated` / `flag_deleted` as changes commit.

    A `snapshot` can be sent again at any time (when this connection fell behind);
    clients should replace their whole cache when they get one.
    """
    broker = runtime.broker
    async with broker.subscribe(env.id) as sub:
        resync = True
        while True:
            if resync:
                # Under the lock no change can commit, so after draining, the queue
                # holds exactly the changes committed after this snapshot.
                async with broker.lock:
                    sub.drain()
                    snap = await _load_snapshot(runtime, env)
                yield ServerSentEvent(event="snapshot", data=snap)
                resync = False
            item = await sub.get()
            if isinstance(item, Resync):
                resync = True
            elif item.flag is not None:
                yield ServerSentEvent(event="flag_updated", data=item.flag)
            else:
                yield ServerSentEvent(event="flag_deleted", data={"key": item.key})


async def _load_snapshot(runtime: Runtime, env: Environment) -> Snapshot:
    async with runtime.sessionmaker() as session:
        flags = await store.list_flags(session, env)
        return Snapshot(environment=env.key, flags=[store.to_config(f) for f in flags])
