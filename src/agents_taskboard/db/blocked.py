"""Spec "blocked" (S-140 Q12, Q13): a stored status recomputed by every event that can change it.

A live, non-archived spec is blocked only while a task linked to it has an open decision
(question or approval, any task status); a spec in review or approved without one shows its own
status (the owner dropped the review clause, S-140 Q12). `previous_status` remembers the
status it left and unblocking restores it. Callers run `sync_blocked` in the transaction of the
event; it row-locks the spec itself. A block does not bump the spec version: it follows
decisions, and a writer's PATCH stays valid across it. Lock order is spec before task
everywhere (`lock_task_spec` takes a task's spec before the task).

One rule queues the start of an unblocked approved spec: every move from blocked (under approved
or in_progress) back to it, whatever caused it (answer, withdraw, expiry, task unlink or move),
queues one start, deduplicated by `insert_start`. Only the two approval writers (`patch_spec`,
`approve_on_last_answer`) opt out: `record_spec_update` queues their approval start. A task status
change never moves the block (decisions on tasks of any status count).
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.events import append_spec_event, notify_spec_changed

# the decisions that block a spec (Q12): open, any kind, on any linked task of any status; the
# agent approval check and the gate (`open_spec_decisions`) read the same set
OPEN_ON_SPEC = (
    "FROM decisions d JOIN tasks t ON t.id = d.task_id WHERE t.spec_id = %s AND d.status = 'open'"
)
OPEN_COUNTS = (
    "SELECT count(*) FILTER (WHERE d.kind = 'question'),"
    f" count(*) FILTER (WHERE d.kind = 'approval') {OPEN_ON_SPEC}"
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
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    *,
    queue_start: bool = True,
    owner_session: str | None = None,
) -> Transition | None:
    """Move the spec into blocked (remembering its status) or back out (restoring it) as its
    open decisions and status require; records `spec_blocked` / `spec_unblocked`. None when
    nothing changed (also for a deleted or archived spec). Unblocking to approved or in_progress
    queues a start (`owner_session`: the session that resolved the block, if any) unless
    `queue_start` is False."""
    cur = await conn.execute(
        "SELECT status, previous_status, project FROM specs"
        " WHERE id = %s AND deleted_at IS NULL FOR UPDATE",
        (spec_id,),
    )
    row = await cur.fetchone()
    if row is None or row[0] == "archived":
        return None
    status, previous, project = row
    questions, approvals = await (await conn.execute(OPEN_COUNTS, (spec_id,))).fetchone()
    want = questions + approvals > 0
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
    if dst in ("approved", "in_progress") and queue_start:
        await _queue_unblocked(conn, spec_id, event_id, project, dst, owner_session)
    await notify_spec_changed(conn, spec_id)
    return Transition(event_id, src, dst)


async def _queue_unblocked(
    conn: psycopg.AsyncConnection,
    spec_id: int,
    event_id: int,
    project: str,
    dst: str,
    owner_session: str | None,
) -> None:
    """Queue the start of a spec unblocked back to approved or in_progress, keyed by the
    `spec_unblocked` event. Trigger `unblock` (resume) when the spec is in_progress or a start of
    it was already handled, else `approval`: the spec was approved while blocked and nobody ever
    took it into implementation."""
    from agents_taskboard.db.spec_starts import insert_start

    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM spec_starts WHERE spec_id = %s AND status = 'handled')",
        (spec_id,),
    )
    started = (await cur.fetchone())[0]
    await insert_start(
        conn,
        spec_id,
        event_id,
        project,
        trigger="unblock" if started or dst == "in_progress" else "approval",
        owner_session=owner_session,
    )
