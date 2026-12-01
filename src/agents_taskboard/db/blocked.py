"""Spec "blocked" (S-140 Q12, Q13): a stored status recomputed by every event that can change it.

A live, non-archived spec is blocked while any task linked to it has an open decision (question
or approval, any task status) or while its own status is `review` (waiting for the user's approve
click). `previous_status` remembers the status it left and unblocking restores it. Callers run
`sync_blocked` in the transaction of the event; it row-locks the spec itself. A block does not
bump the spec version: it follows decisions, and a writer's PATCH stays valid across it. Lock
order is spec before task everywhere (`lock_task_spec` takes a task's spec before the task).
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.events import append_spec_event, notify_spec_changed

OPEN_COUNTS = (
    "SELECT count(*) FILTER (WHERE d.kind = 'question'),"
    " count(*) FILTER (WHERE d.kind = 'approval') FROM decisions d"
    " JOIN tasks t ON t.id = d.task_id WHERE t.spec_id = %s AND d.status = 'open'"
)


@dataclass(frozen=True)
class Transition:
    """One move into (`to == "blocked"`) or out of blocked, with its spec event id."""

    event_id: int
    from_status: str
    to_status: str


def underlying(status: str, previous_status: str | None) -> str:
    """The status a spec has under a block (the stored one when not blocked)."""
    return previous_status if status == "blocked" and previous_status else status


async def lock_task_spec(conn: psycopg.AsyncConnection, task_id: int) -> int | None:
    """Row-lock the spec the task is linked to (before the task itself); its id, or None."""
    locked = None
    while True:
        cur = await conn.execute("SELECT spec_id FROM tasks WHERE id = %s", (task_id,))
        row = await cur.fetchone()
        spec_id = row[0] if row else None
        if spec_id is None or spec_id == locked:
            return spec_id
        await conn.execute("SELECT 1 FROM specs WHERE id = %s FOR UPDATE", (spec_id,))
        locked = spec_id


async def sync_blocked(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int
) -> Transition | None:
    """Move the spec into blocked (remembering its status) or back out (restoring it) as its
    open decisions and status require; records `spec_blocked` / `spec_unblocked`. None when
    nothing changed (also for a deleted or archived spec)."""
    cur = await conn.execute(
        "SELECT status, previous_status FROM specs WHERE id = %s AND deleted_at IS NULL FOR UPDATE",
        (spec_id,),
    )
    row = await cur.fetchone()
    if row is None or row[0] == "archived":
        return None
    status, previous = row
    questions, approvals = await (await conn.execute(OPEN_COUNTS, (spec_id,))).fetchone()
    want = questions + approvals > 0 or underlying(status, previous) == "review"
    if want == (status == "blocked"):
        return None
    if want:
        await conn.execute(
            "UPDATE specs SET status = 'blocked', previous_status = status,"
            " updated_at = now() WHERE id = %s",
            (spec_id,),
        )
        kind, src, dst = "spec_blocked", status, "blocked"
    else:
        await conn.execute(
            "UPDATE specs SET status = previous_status, previous_status = NULL,"
            " updated_at = now() WHERE id = %s",
            (spec_id,),
        )
        kind, src, dst = "spec_unblocked", "blocked", previous
    detail = {
        "status": {"from": src, "to": dst},
        "open_questions": questions,
        "pending_approvals": approvals,
    }
    event_id = await append_spec_event(conn, spec_id, actor, kind, detail)
    await notify_spec_changed(conn, spec_id)
    return Transition(event_id, src, dst)
