"""The hook-event outbox (S-215). Rows are inserted in the transaction of the write they report
and flipped pending -> sent by the notifier, through status-guarded updates."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import psycopg


async def enqueue_hook_event(
    conn: psycopg.AsyncConnection,
    kind: str,
    project: str,
    actor_kind: str,
    *,
    spec: str | None = None,
    task: str | None = None,
    detail: str | None = None,
    actor_session: str | None = None,
) -> None:
    """Queue one event for the orchestrator's hook route, in the caller's transaction.
    `actor_session` is the acting agent's session, None for a user."""
    await conn.execute(
        "INSERT INTO hook_events (kind, project, spec, task, actor_kind, detail, actor_session)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (kind, project, spec, task, actor_kind, detail, actor_session),
    )


async def enqueue_task_updated(
    conn: psycopg.AsyncConnection,
    actor_kind: str,
    actor_session: str | None,
    project: str,
    task: str,
    changed: Iterable[str],
) -> None:
    """Queue one `task_updated` event for one task write. The detail is `status` when the status
    changed, else `assignee` when the assignee did, `comment` for a comment (changed
    `{"comment"}`), else `fields`."""
    keys = set(changed)
    detail = (
        "status"
        if "status" in keys
        else "assignee"
        if "assignee_session" in keys
        else "comment"
        if "comment" in keys
        else "fields"
    )
    await enqueue_hook_event(
        conn,
        "task_updated",
        project,
        actor_kind,
        task=task,
        detail=detail,
        actor_session=actor_session,
    )


@dataclass(frozen=True)
class HookEvent:
    id: int
    kind: str
    project: str
    spec: str | None
    task: str | None
    actor_kind: str
    detail: str | None
    actor_session: str | None

    def body(self) -> dict[str, str | None]:
        return {
            "kind": self.kind,
            "project": self.project,
            "spec": self.spec,
            "task": self.task,
            "actor_kind": self.actor_kind,
            "detail": self.detail,
            "actor_session": self.actor_session,
        }


async def claim_hook_event(conn: psycopg.AsyncConnection) -> HookEvent | None:
    """Lock the oldest due pending event no other notifier holds; the caller keeps the
    transaction open across the send and `mark_hook_event_sent`."""
    cur = await conn.execute(
        "SELECT id, kind, project, spec, task, actor_kind, detail, actor_session FROM hook_events"
        " WHERE status = 'pending' AND next_attempt_at <= now()"
        " ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"
    )
    row = await cur.fetchone()
    return HookEvent(*row) if row else None


async def mark_hook_event_sent(conn: psycopg.AsyncConnection, event_id: int) -> bool:
    """Flip one pending event to sent; False when it was not pending."""
    cur = await conn.execute(
        "UPDATE hook_events SET status = 'sent', sent_at = now()"
        " WHERE id = %s AND status = 'pending'",
        (event_id,),
    )
    return cur.rowcount == 1


async def schedule_hook_event_retry(
    conn: psycopg.AsyncConnection, event_id: int, base_seconds: float, max_seconds: float
) -> None:
    """After a failed send: count the attempt and push the next one out by base * 2^attempts
    seconds, capped at max_seconds. Only a still-pending row changes."""
    await conn.execute(
        "UPDATE hook_events SET attempts = attempts + 1,"
        " next_attempt_at = now() + make_interval(secs =>"
        "   LEAST(%s::float8 * power(2, LEAST(attempts, 30)), %s::float8))"
        " WHERE id = %s AND status = 'pending'",
        (base_seconds, max_seconds, event_id),
    )
