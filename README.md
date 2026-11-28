# flagpole

A small feature-flag service: targeting rules, deterministic percentage rollouts,
push updates over Server-Sent Events, and an in-process Python SDK that evaluates
flags locally.

Built with FastAPI, SQLAlchemy 2 (async), SQLite and Alembic.

## What it does

- **Flags per environment.** The first migration creates `dev` and `prod`, each with
  its own random SDK key.
- **Targeting rules.** A flag has an ordered list of rules. Each rule is a set of
  clauses (`eq`, `in`, `semver_gte`, `regex`) on user attributes, and all clauses
  must match. The first matching rule wins; otherwise the flag's default rollout applies.
- **Deterministic rollouts.** Percentages are in basis points (0 to 10,000). A user's
  bucket is a hash of the flag key and user key, so it is the same on every process
  and every restart. Raising a rollout only adds users and never removes anyone.
- **One evaluator.** The server and the SDK import the same `flagpole.evaluate`, so
  results match wherever a flag is evaluated.
- **Live updates.** `GET /sdk/stream` sends a full snapshot, then `flag_updated` and
  `flag_deleted` events in commit order. A subscriber that falls behind gets a new
  snapshot instead of a gap.
- **Audit log.** Every create, update and delete records the admin's name and the
  flag's state before and after the change.
- **Safe concurrent edits.** Responses carry an `ETag` with the flag version. Send it
  back as `If-Match` and a stale write returns `412` instead of overwriting.

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
export FLAGPOLE_ADMIN_KEYS="alice:$(openssl rand -hex 24)"
uv run alembic upgrade head
uv run uvicorn flagpole.app:create_app --factory
```

Admin keys are comma-separated `name:key` pairs. Each key must be at least 24
characters long, and the name is what the audit log records. The database defaults to
`./flagpole.db`; set `FLAGPOLE_DATABASE_URL` to change it. Settings can also come
from a `.env` file.

The interactive API docs are at <http://localhost:8000/docs>.

## Using the API

```sh
ADMIN="Authorization: Bearer ${FLAGPOLE_ADMIN_KEYS#*:}"

# Find the SDK keys
curl -s -H "$ADMIN" localhost:8000/admin/environments

# Turn on new-checkout for Pro users on app version 2.4 or newer, and for 10% of everyone else
curl -s -H "$ADMIN" -H 'Content-Type: application/json' \
  localhost:8000/admin/environments/dev/flags -d '{
    "key": "new-checkout",
    "enabled": true,
    "rules": [{
      "clauses": [
        {"attribute": "plan", "op": "eq", "values": ["pro"]},
        {"attribute": "app_version", "op": "semver_gte", "values": ["2.4.0"]}
      ]
    }],
    "rollout_bp": 1000
  }'

# Update with lost-update protection
curl -s -X PUT -H "$ADMIN" -H 'If-Match: "1"' -H 'Content-Type: application/json' \
  localhost:8000/admin/environments/dev/flags/new-checkout -d '{"enabled": false}'

# Who changed what
curl -s -H "$ADMIN" 'localhost:8000/admin/environments/dev/audit?flag=new-checkout'
```

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/admin/environments` | admin | List environments and their SDK keys |
| `GET` / `POST` | `/admin/environments/{env}/flags` | admin | List or create flags |
| `GET` / `PUT` / `DELETE` | `/admin/environments/{env}/flags/{key}` | admin | Read, replace or delete a flag |
| `GET` | `/admin/environments/{env}/audit` | admin | Audit log, newest first (`flag`, `limit`, `before`) |
| `GET` | `/sdk/flags` | SDK key | Snapshot of every flag in the key's environment |
| `POST` | `/sdk/evaluate` | SDK key | Evaluate flags on the server for one user |
| `GET` | `/sdk/stream` | SDK key | SSE stream: `snapshot`, `flag_updated`, `flag_deleted` |

## Python SDK

```python
import asyncio

from flagpole import User
from flagpole.client import FlagpoleClient


async def main() -> None:
    async with FlagpoleClient("http://localhost:8000", sdk_key) as flags:
        async with asyncio.timeout(10):
            await flags.wait_until_ready()

        user = User(key="user-42", attributes={"plan": "pro", "app_version": "2.5.1"})
        if flags.is_enabled("new-checkout", user):
            ...
```

The client keeps the environment's flags in memory and updates them from the stream.
`is_enabled` is a synchronous dictionary lookup plus evaluation, so it is cheap
enough to call on every request. If the connection drops, the client reconnects with
jittered exponential backoff and keeps serving the last known flags. If the server
rejects the SDK key, it stops and records the error on `flags.error` rather than retrying.

## Design notes

- **Bucketing:** SHA-1 of `flag_key \0 user_key`. The top 64 bits are scaled into
  `[0, 10000)` with a multiply-shift, which avoids modulo bias. A user is in a rollout
  of `p` basis points when their bucket is below `p`. Hypothesis tests cover
  stability, monotonicity and distribution.
- **Ordering:** commits and broker publishes happen under one lock. A new stream
  subscriber takes its snapshot under that same lock, so it can't miss a change or
  apply one twice.
- **Scope:** the broker is in-process, so this runs as a single server process.
  Running more than one would need an external pub/sub such as Postgres
  `LISTEN/NOTIFY` or Redis.

## Development

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

The tests cover the evaluator and semver parsing (including property-based tests),
the admin and SDK APIs, stream ordering and resync, the client's reconnect and auth
handling, and the migrations (checked against the models, plus a downgrade).

## License

MIT
