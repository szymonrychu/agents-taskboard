"""Spec autostart (S-51): what the notifier does with spec starts.

`handle_new`: a live owner session gets the spec attached, the orchestrator sends the text (never
gated by limits or usage, Q10); with no owner, or an owner that is gone or being deleted, the
start joins its project's queue. `run_queues`: the head of each project's queue starts an
implementation session when the project is configured, under its active-session limit and its
usage ceiling (Q11-Q14); queued rows never expire (Q9).
"""

from __future__ import annotations

import dataclasses
import logging
import random
from collections import Counter
from datetime import UTC, datetime
from typing import Protocol

from agents_common.orchestrator import (
    NotFound,
    OrchestratorClient,
    OrchestratorError,
    OrchestratorUnavailable,
    Session,
    UsageQuotaRefused,
)
from agents_common.runs import running_session
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agents_taskboard.api.actors import Actor
from agents_taskboard.db import spec_starts
from agents_taskboard.db.events import (
    append_event,
    append_spec_event,
    notify_changed,
    notify_spec_changed,
)
from agents_taskboard.db.hook_events import enqueue_task_updated
from agents_taskboard.db.project_settings import AutostartSettings, settings_for
from agents_taskboard.db.spec_starts import SpecStart, SpecStartStore
from agents_taskboard.db.specs import add_plain_comment as add_plain_spec_comment
from agents_taskboard.db.specs import clear_assignee, record_spec_update, spec_key, spec_owner
from agents_taskboard.db.steps import gate_task_id, in_progress_specs, release_in_progress
from agents_taskboard.db.tasks import add_comment, task_key
from agents_taskboard.usage import UsageReading, usage_gate

log = logging.getLogger(__name__)

AUTOSTART_ACTOR = Actor(kind="agent", slug="taskboard-autostart")
SESSION_ENDED_ACTOR = Actor(kind="agent", slug="session_ended")
SPEC_TRIGGER = {"approval": "approved", "unblock": "unblocked"}


def start_slug(spec_id: int, ordinal: int) -> str:
    """The deterministic slug of a start's session (a 409 on create adopts it)."""
    return f"spec-s-{spec_id}-impl-{ordinal}"


class UsageSource(Protocol):
    """What the gate reads: `UsageClient` (None when agents-usage has no usable answer)."""

    async def current(self) -> UsageReading | None: ...


async def _candidates(conn, start: SpecStart, spec: dict) -> list[str]:
    """Every session that may already work on the spec (S-140 Q9), most specific first: the
    spec's assignee, its creator, its gate task's assignee, its step tasks' assignees, the start's
    asking session and the session of its last started start."""
    gate = await gate_task_id(conn, start.spec_id)
    gate_assignee = None
    if gate is not None:
        cur = await conn.execute("SELECT assignee_session FROM tasks WHERE id = %s", (gate,))
        gate_assignee = (await cur.fetchone())[0]
    cur = await conn.execute(
        "SELECT DISTINCT assignee_session FROM tasks WHERE spec_id = %s AND step IS NOT NULL"
        " AND status <> 'dropped' AND assignee_session IS NOT NULL",
        (start.spec_id,),
    )
    step_assignees = [r[0] for r in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT session_id FROM spec_starts WHERE spec_id = %s AND session_id IS NOT NULL"
        " ORDER BY ordinal DESC LIMIT 1",
        (start.spec_id,),
    )
    last = await cur.fetchone()
    found = (
        spec["assignee_session"],
        spec["created_by_session"],
        gate_assignee,
        *sorted(step_assignees),
        start.owner_session,
        last[0] if last else None,
    )
    return list(dict.fromkeys(c for c in found if c is not None))


async def live_spec_session(
    client: OrchestratorClient, spec_id: int, candidates: list[str], own_slug: str | None = None
) -> str | None:
    """The first live (desired active) candidate, else a live session named
    `spec-s-<id>-impl-*` other than `own_slug` (a start's own crash-leftover session is not an
    owner); None when no session works on the spec. The orchestrator has no filter by slug
    prefix, so the prefix check reads the whole session list (one call)."""
    for session_id in candidates:
        if await running_session(client, session_id) is not None:
            return session_id
    return live_in(await client.list_sessions(), spec_id, [], own_slug)


def live_in(
    sessions: list[Session], spec_id: int, candidates: list[str], own_slug: str | None = None
) -> str | None:
    """`live_spec_session` over an already fetched session list: the first desired-active
    candidate, else a desired-active `spec-s-<id>-impl-*` session, else None."""
    alive = {str(s.id): s for s in sessions if s.desired == "active"}
    for session_id in candidates:
        if session_id in alive:
            return session_id
    prefix = f"spec-s-{spec_id}-impl-"
    return next(
        (sid for sid, s in alive.items() if s.slug.startswith(prefix) and s.slug != own_slug), None
    )


async def _attach(client: OrchestratorClient, session_id: str, start: SpecStart) -> int | None:
    """Attach the spec to the live session (the orchestrator queues the approved or unblocked
    text); None when the session is gone or being deleted, so the start joins the queue."""
    try:
        return await client.attach_spec(
            session_id, spec_key(start.spec_id), SPEC_TRIGGER[start.trigger]
        )
    except NotFound:
        return None
    except OrchestratorError as exc:
        if exc.code == "session_deleting":
            return None
        raise


async def handle_new(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    backoff_base: float,
    backoff_max: float,
) -> bool | None:
    """Handle one due `new` start. None: nothing due; True: the row moved on (nudged, queued or
    failed); False: the orchestrator failed, the row stays `new` on its own retry schedule. A
    live spec session (any candidate, S-140 Q9) is nudged instead of starting one; an unblock
    start nudges it to continue (Q10)."""
    failed = None
    async with pool.connection() as conn:
        start = await spec_starts.claim_new(conn)
        if start is None:
            return None
        cur = await conn.cursor(row_factory=dict_row).execute(
            "SELECT assignee_session, created_by_session,"
            " coalesce(previous_status, status) AS status FROM specs"
            " WHERE id = %s AND deleted_at IS NULL",
            (start.spec_id,),
        )
        spec = await cur.fetchone()
        if spec is None:
            await spec_starts.mark_failed(conn, start.id, "new", "spec_deleted")
            return True
        reason = invalid_reason(spec["status"], start.trigger)
        if reason is not None:
            await _drop_invalid(conn, start, "new", reason)
            return True
        owner = await spec_owner(
            conn, start.spec_id, spec["assignee_session"], spec["created_by_session"]
        )
        candidates = await _candidates(conn, start, spec)
        try:
            nudged = None
            live = await live_spec_session(client, start.spec_id, candidates)
            if live is not None:
                owner = live
                nudged = await _attach(client, owner, start)
        except OrchestratorError as exc:
            if exc.status == 422:
                await _fail_rejected(conn, start, exc)
                return True
            log.warning("spec start %s: nudge failed, will retry: %s", start.id, exc)
            failed = start.id
        except OrchestratorUnavailable as exc:
            log.warning("spec start %s: nudge failed, will retry: %s", start.id, exc)
            failed = start.id
        else:
            await _settle_new(conn, start, owner, nudged)
            return True
    # the claim transaction wrote nothing; count the failed attempt in a separate one
    async with pool.connection() as conn:
        await spec_starts.retry_later(conn, failed, "new", backoff_base, backoff_max)
    return False


async def _skipped_live_owner(conn, start: SpecStart, owner: str | None) -> None:
    """Spec event: the start created no session because a live owner works on the spec."""
    detail = {"reason": "live_owner", "session": owner}
    await append_spec_event(conn, start.spec_id, AUTOSTART_ACTOR, "implementation_skipped", detail)


async def _record_nudged(conn, start: SpecStart, owner: str | None) -> None:
    """Spec events of a start a live session took: triggered (nudged) and skipped (live owner)."""
    detail = {"start_id": start.id, "mode": "nudged", "session_id": owner}
    await append_spec_event(
        conn, start.spec_id, AUTOSTART_ACTOR, "implementation_triggered", detail
    )
    await _skipped_live_owner(conn, start, owner)


async def _settle_new(conn, start: SpecStart, owner: str | None, nudged: object) -> None:
    """Record a `new` start as nudged (a live session took it) or queue it."""
    if nudged is not None:
        if await spec_starts.mark_nudged(conn, start.id, owner, str(nudged)):
            await _record_nudged(conn, start, owner)
    else:
        position = await spec_starts.enqueue(conn, start.id, start.owner_session or owner)
        detail = {"start_id": start.id, "project": start.project, "position": position}
        await append_spec_event(
            conn, start.spec_id, AUTOSTART_ACTOR, "implementation_queued", detail
        )
    await notify_spec_changed(conn, start.spec_id)


async def _fail_rejected(
    conn, start: SpecStart, exc: OrchestratorError, state: str = "new"
) -> None:
    """A 422 (unknown_spec / spec_project_mismatch) never succeeds on retry: fail the start."""
    error = exc.code or "orchestrator_rejected"
    if await spec_starts.mark_failed(conn, start.id, state, error):
        await _trigger_failed(conn, start, error)


async def _trigger_failed(conn, start: SpecStart, error: str) -> None:
    detail = {"start_id": start.id, "error": error}
    await append_spec_event(
        conn, start.spec_id, AUTOSTART_ACTOR, "implementation_trigger_failed", detail
    )
    await notify_spec_changed(conn, start.spec_id)


def invalid_reason(status: str, trigger: str) -> str | None:
    """Why a start may not run on a spec with `status` (the one under a block), or None. An
    approved spec runs any start; an in_progress one only a resume (`unblock`), since an approval
    start would put a second implementation on it (S-182 Q2 B)."""
    if status == "approved" or (status == "in_progress" and trigger == "unblock"):
        return None
    return "spec_in_progress" if status == "in_progress" else "spec_not_approved"


async def _drop_invalid(conn, start: SpecStart, from_status: str, reason: str) -> bool:
    """Remove a start its spec no longer allows (`invalid_reason`), with a spec event."""
    if not await spec_starts.drop_invalid(conn, start.id, from_status, reason):
        return False
    detail = {"start_id": start.id, "reason": reason}
    await append_spec_event(
        conn, start.spec_id, AUTOSTART_ACTOR, "implementation_trigger_removed", detail
    )
    await notify_spec_changed(conn, start.spec_id)
    return True


async def _hold_preset_not_found(
    pool: AsyncConnectionPool,
    start: SpecStart,
    now: datetime,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """Put the start back at the head with a backoff so the next pass does not hammer the
    orchestrator; the first hold comments and notifies, later ones change nothing visible."""
    async with pool.connection() as conn:
        if not await spec_starts.requeue_head(conn, start.id, "preset_not_found", now):
            return False
        await spec_starts.retry_later(conn, start.id, "queued", backoff_base, backoff_max)
        if start.hold_reason == "preset_not_found":
            return False
        await _post_hold_comment(conn, start, "preset_not_found")
        await notify_spec_changed(conn, start.spec_id)
    return True


async def _dispatch_start(  # noqa: PLR0911
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    start: SpecStart,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """Create the in-progress start's session with its spec (the orchestrator makes it the
    spec's assignee and queues the start text), at most once. Returns True: the row always leaves
    `in_progress` (handled, failed or back at the queue head), except when a concurrent writer
    already moved it."""
    assert start.slug is not None and start.preset_id is not None
    store = SpecStartStore(pool)
    now = datetime.now(UTC)
    try:
        if start.session_id is None:
            session = await client.create_session(
                start.preset_id,
                start.slug,
                project=start.project,
                spec_key=spec_key(start.spec_id),
                spec_trigger=SPEC_TRIGGER[start.trigger],
            )
            await store.set_session(start.id, str(session.id))
            start = dataclasses.replace(start, session_id=str(session.id))
    except UsageQuotaRefused as exc:
        log.info("spec start %s: usage refused, held until %s", start.id, exc.retry_at(now))
        async with pool.connection() as conn:
            moved = await spec_starts.requeue_head(
                conn, start.id, "usage_refused", exc.retry_at(now)
            )
            await notify_spec_changed(conn, start.spec_id)
        return moved
    except NotFound:
        log.warning("spec start %s: preset %s not found, held", start.id, start.preset_id)
        return await _hold_preset_not_found(pool, start, now, backoff_base, backoff_max)
    except OrchestratorError as exc:
        # a permanent 4xx (422 unknown project, 400, 403) never succeeds on retry and would block
        # the project's queue at the head: fail the start instead
        error = exc.code or "orchestrator_rejected"
        log.warning("spec start %s: orchestrator rejected the start: %s", start.id, exc)
        async with pool.connection() as conn:
            if not await spec_starts.mark_failed(conn, start.id, "in_progress", error):
                return False
            await _trigger_failed(conn, start, error)
        return True
    except OrchestratorUnavailable as exc:
        return await _requeue_unavailable(pool, start, exc, backoff_base, backoff_max)
    if not await store.finish(start.id, "handled", None):
        return False
    async with pool.connection() as conn:
        detail = {
            "start_id": start.id,
            "mode": "started",
            "slug": start.slug,
            "session_id": start.session_id,
        }
        await append_spec_event(
            conn, start.spec_id, AUTOSTART_ACTOR, "implementation_triggered", detail
        )
        await notify_spec_changed(conn, start.spec_id)
    return True


async def _requeue_unavailable(
    pool: AsyncConnectionPool,
    start: SpecStart,
    exc: Exception,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """The orchestrator failed: put the start back at the queue head and retry later."""
    log.warning("spec start %s: orchestrator failed, will retry: %s", start.id, exc)
    async with pool.connection() as conn:
        moved = await spec_starts.requeue_head(
            conn, start.id, "orchestrator_unavailable", datetime.now(UTC)
        )
        if moved:
            await spec_starts.retry_later(conn, start.id, "queued", backoff_base, backoff_max)
        await notify_spec_changed(conn, start.spec_id)
    return moved


async def _dispatch_rechecked(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    start: SpecStart,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """`_dispatch_start` after a live-owner recheck for a start with no session yet: a spec
    that gained a live owner creates no session, the owner is attached and notified instead;
    an unreachable orchestrator requeues the start rather than risk a duplicate."""
    if start.session_id is None:
        try:
            skipped = await _skip_for_live_owner(pool, client, start)
        except OrchestratorError as exc:
            if exc.status == 422:
                async with pool.connection() as conn:
                    await _fail_rejected(conn, start, exc, "in_progress")
                return True
            return await _requeue_unavailable(pool, start, exc, backoff_base, backoff_max)
        except OrchestratorUnavailable as exc:
            return await _requeue_unavailable(pool, start, exc, backoff_base, backoff_max)
        if skipped is not None:
            return skipped
    return await _dispatch_start(pool, client, start, backoff_base, backoff_max)


async def _skip_for_live_owner(
    pool: AsyncConnectionPool, client: OrchestratorClient, start: SpecStart
) -> bool | None:
    """Attach a live owner of the start's spec instead of creating a session: the settled
    result of `_settle_skipped`, or None when nobody live works on the spec (or the owner is
    gone), so the caller creates the session."""
    owner = await _live_owner(pool, client, start)
    if owner is None:
        return None
    nudged = await _attach(client, owner, start)
    if nudged is None:
        return None
    return await _settle_skipped(pool, start, owner, nudged)


async def _live_owner(
    pool: AsyncConnectionPool, client: OrchestratorClient, start: SpecStart
) -> str | None:
    """The live session already working on the start's spec, or None."""
    async with pool.connection() as conn:
        cur = await conn.cursor(row_factory=dict_row).execute(
            "SELECT assignee_session, created_by_session FROM specs WHERE id = %s",
            (start.spec_id,),
        )
        spec = await cur.fetchone()
        candidates = await _candidates(conn, start, spec)
    return await live_spec_session(client, start.spec_id, candidates, start.slug)


async def _settle_skipped(
    pool: AsyncConnectionPool, start: SpecStart, owner: str, message_id: object
) -> bool:
    """Close an `in_progress` start whose spec has a live owner: handled as nudged, with an
    `implementation_skipped` event; True unless a concurrent writer already moved the row."""
    async with pool.connection() as conn:
        if not await spec_starts.mark_nudged(conn, start.id, owner, str(message_id), "in_progress"):
            return False
        await _record_nudged(conn, start, owner)
        await notify_spec_changed(conn, start.spec_id)
    return True


async def resume_in_progress(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """Dispatch again every `in_progress` row (a crash leftover): the stored slug (a 409 on
    create adopts the session), session id, message id and the marker make it idempotent."""
    async with pool.connection() as conn:
        rows = await spec_starts.in_progress(conn)
    changed = False
    for start in rows:
        if await _dispatch_rechecked(pool, client, start, backoff_base, backoff_max):
            changed = True
    return changed


async def _hold_unresolved(pool: AsyncConnectionPool, head: SpecStart, reason: str) -> None:
    """Keep the head queued with hold `reason` (no resolvable preset) and say so once, on the
    first hold, on the gate task (else on the spec). The next pass retries."""
    async with pool.connection() as conn:
        if not await spec_starts.set_hold(conn, head.id, reason):
            return
        await _post_hold_comment(conn, head, reason)
        await notify_spec_changed(conn, head.spec_id)


async def _post_hold_comment(conn, head: SpecStart, reason: str) -> None:
    key = spec_key(head.spec_id)
    why = (
        "the preset no longer exists" if reason == "preset_not_found" else "no preset is resolvable"
    )
    body = (
        f"Spec {key} was approved but its implementation session cannot start yet: {why}. It stays"
        " queued and starts once the spec or the project has a valid default preset."
    )
    gate = await gate_task_id(conn, head.spec_id)
    if gate is not None:
        await add_comment(conn, AUTOSTART_ACTOR, gate, body)
    else:
        await add_plain_spec_comment(conn, AUTOSTART_ACTOR, head.spec_id, body)


async def _serve_project(  # noqa: C901, PLR0911
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    project: str,
    settings: AutostartSettings,
    active: int,
    reading: UsageReading | None,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """Hold or start the head of one project's queue; True when a row changed status."""
    async with pool.connection() as conn:
        head = await spec_starts.queue_head(conn, project)
        if head is None:
            return False
        cur = await conn.execute(
            "SELECT next_attempt_at > now() FROM spec_starts WHERE id = %s", (head.id,)
        )
        if (await cur.fetchone())[0]:
            return False
        hold: str | None = None
        if not settings.on:
            hold = "autostart_off"
        elif active >= settings.max_active_sessions:
            hold = "at_limit"
        else:
            gate = usage_gate(reading, settings.max_usage_pct)
            if gate != "ok":
                hold = gate
        if hold is not None:
            await spec_starts.set_hold(conn, head.id, hold)
            return False
        cur = await conn.execute(
            "SELECT preset_id, coalesce(previous_status, status) FROM specs"
            " WHERE id = %s AND deleted_at IS NULL",
            (head.spec_id,),
        )
        spec = await cur.fetchone()
        if spec is None:
            return await spec_starts.mark_failed(conn, head.id, "queued", "spec_deleted")
        reason = invalid_reason(spec[1], head.trigger)
        if reason is not None:
            return await _drop_invalid(conn, head, "queued", reason)
    preset = spec[0] or settings.preset_id
    if preset is None:
        await _hold_unresolved(pool, head, "no_preset")
        return False
    slug = start_slug(head.spec_id, head.ordinal)
    async with pool.connection() as conn:
        # under the queue lock: a move or remove since the head was read wins this pass
        await spec_starts.lock_queue(conn, project)
        current = await spec_starts.queue_head(conn, project)
        if current is None or current.id != head.id:
            return False
        if not await spec_starts.begin_start(conn, head.id, slug, preset):
            return False
    started = dataclasses.replace(current, status="in_progress", slug=slug, preset_id=preset)
    return await _dispatch_rechecked(pool, client, started, backoff_base, backoff_max)


async def _requeue_orphaned(
    pool: AsyncConnectionPool, nudged: list[tuple[int, int, str, str]], alive: set[str]
) -> bool:
    """Queue again the nudged starts whose owner session ended while the spec is still approved
    (S-251): the owner closed without implementing, so nobody works on it."""
    moved = False
    for start_id, spec_id, project, owner in nudged:
        if owner in alive:
            continue
        async with pool.connection() as conn:
            if not await spec_starts.requeue_nudged(conn, start_id, spec_id, project):
                continue
            await clear_assignee(conn, spec_id, owner)
            detail = {"start_id": start_id, "project": project, "reason": "owner_ended"}
            await append_spec_event(conn, spec_id, AUTOSTART_ACTOR, "implementation_queued", detail)
            await notify_spec_changed(conn, spec_id)
        moved = True
    return moved


async def _release_abandoned(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    working: list[tuple[int, str | None, list[str]]],
    sessions: list[Session],
) -> bool:
    """Return to approved every in_progress spec with no live session (assignee, step
    assignees, `spec-s-<id>-impl-*`), reopening the ended sessions' steps and queuing a resume
    start (S-269). Each candidate missing from the list is confirmed gone with
    `running_session` first; any error leaves that spec for the next pass."""
    moved = False
    for spec_id, assignee, candidates in working:
        if live_in(sessions, spec_id, candidates) is not None:
            continue
        try:
            if any([await running_session(client, sid) is not None for sid in candidates]):
                continue
            async with pool.connection() as conn:
                if await release_in_progress(
                    conn, SESSION_ENDED_ACTOR, spec_id, assignee, candidates
                ):
                    moved = True
        except Exception:
            log.exception("releasing in_progress spec %s failed", spec_key(spec_id))
    return moved


MAX_ENDED_CONFIRMS = 20  # distinct sessions confirmed per pass; the rest wait for the next


async def _assigned(conn) -> dict[str, tuple[list[int], list[int]]]:
    """Session id -> (spec ids, task ids) it is assignee of: specs not archived or deleted, tasks
    open or in_progress. Specs working in_progress (also under a block) and their in_progress
    step tasks are left to `_release_abandoned`, which also reopens the steps; every other task
    of those specs is swept here."""
    out: dict[str, tuple[list[int], list[int]]] = {}
    cur = await conn.execute(
        "SELECT assignee_session, id FROM specs WHERE assignee_session IS NOT NULL"
        " AND deleted_at IS NULL AND status <> 'archived'"
        " AND coalesce(previous_status, status) <> 'in_progress'"
    )
    for sid, spec_id in await cur.fetchall():
        out.setdefault(sid, ([], []))[0].append(spec_id)
    cur = await conn.execute(
        "SELECT assignee_session, id FROM tasks WHERE assignee_session IS NOT NULL"
        " AND status IN ('open', 'in_progress') AND NOT (step IS NOT NULL"
        " AND status = 'in_progress' AND EXISTS (SELECT 1 FROM specs s"
        " WHERE s.id = tasks.spec_id AND coalesce(s.previous_status, s.status) = 'in_progress'))"
    )
    for sid, task_id in await cur.fetchall():
        out.setdefault(sid, ([], []))[1].append(task_id)
    return out


async def _clear_task_assignee(conn, task_id: int, session: str) -> bool:
    """Clear a task assignee when it still names `session`, by the task write contract: version
    bump, `updated` event, task-updated hook event, notify. True when this call cleared it."""
    async with conn.transaction():
        cur = await conn.execute(
            "UPDATE tasks SET assignee_session = NULL, version = version + 1, updated_at = now()"
            " WHERE id = %s AND assignee_session = %s AND status IN ('open', 'in_progress')"
            " RETURNING project",
            (task_id, session),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        await append_event(
            conn, task_id, SESSION_ENDED_ACTOR, "updated", {"fields": ["assignee_session"]}
        )
        await enqueue_task_updated(
            conn,
            SESSION_ENDED_ACTOR.kind,
            SESSION_ENDED_ACTOR.session_id,
            row[0],
            task_key(task_id),
            {"assignee_session"},
        )
    await notify_changed(conn, task_id)
    return True


async def _clear_ended(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    assigned: dict[str, tuple[list[int], list[int]]],
    alive: set[str],
) -> bool:
    """Clear the assignee of specs and tasks held by a session that ended (S-372). A random
    sample of at most MAX_ENDED_CONFIRMS of the sessions missing from the live list is confirmed
    with `running_session` per pass (the sample keeps still-running sessions absent from the list
    from starving the ended ones); an error leaves that session's rows for the next pass. The
    UPDATEs are guarded by the assignee, so a concurrent reassign is never overwritten."""
    moved = False
    missing = [s for s in assigned if s not in alive]
    for session in random.sample(missing, min(len(missing), MAX_ENDED_CONFIRMS)):
        spec_ids, task_ids = assigned[session]
        try:
            if await running_session(client, session) is not None:
                continue
            async with pool.connection() as conn:
                for spec_id in spec_ids:
                    if after := await clear_assignee(conn, spec_id, session):
                        detail = {"fields": ["assignee_session"], "by": "session_ended"}
                        await record_spec_update(
                            conn, SESSION_ENDED_ACTOR, spec_id, after, detail, approved=False
                        )
                        moved = True
                for task_id in task_ids:
                    if await _clear_task_assignee(conn, task_id, session):
                        moved = True
        except Exception:
            log.exception("clearing the assignments of ended session %s failed", session)
    return moved


async def run_queues(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    usage: UsageSource | None,
    backoff_base: float,
    backoff_max: float,
) -> bool:
    """One pass over every project queue: resume crash leftovers, then start at most one head
    per project (the next pass recounts the active sessions). True when any row changed
    status. Only one notifier runs (advisory singleton), so check-then-create is safe; a crash
    can overshoot a limit by one."""
    changed = await resume_in_progress(pool, client, backoff_base, backoff_max)
    async with pool.connection() as conn:
        projects = await spec_starts.queued_projects(conn)
        nudged = await spec_starts.nudged_of_approved(conn)
        working = await in_progress_specs(conn)
        assigned = await _assigned(conn)
    if not projects and not nudged and not working and not assigned:
        return changed
    try:
        sessions = await client.list_sessions()
    except (OrchestratorError, OrchestratorUnavailable) as exc:
        log.warning("autostart: session list unavailable, queues held: %s", exc)
        async with pool.connection() as conn:
            for project in projects:
                head = await spec_starts.queue_head(conn, project)
                if head is not None:
                    await spec_starts.set_hold(conn, head.id, "orchestrator_unavailable")
        return changed
    alive = {str(s.id) for s in sessions if s.desired == "active"}
    # an empty list is no proof that every spec session ended: never release on it
    if sessions and await _release_abandoned(pool, client, working, sessions):
        changed = True
    if await _requeue_orphaned(pool, nudged, alive):
        changed = True
        async with pool.connection() as conn:
            projects = await spec_starts.queued_projects(conn)
    if sessions and await _clear_ended(pool, client, assigned, alive):
        changed = True
    active = Counter(s.project for s in sessions if s.desired == "active" and not s.is_superleader)
    reading = None if usage is None else await usage.current()
    async with pool.connection() as conn:
        limits = await settings_for(conn, projects)
    for project in projects:
        if await _serve_project(
            pool,
            client,
            project,
            limits[project],
            active[project],
            reading,
            backoff_base,
            backoff_max,
        ):
            changed = True
    return changed
