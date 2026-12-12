"""Decisions: an agent asks, a user answers once, the asker may withdraw while open.

Answer and withdraw are single status-guarded UPDATEs; the loser of a race matches zero rows.
Like comments they touch `updated_at` but never bump the task version. Closing a task does not
withdraw its open decisions.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

import psycopg
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.blocked import clear_owner_action, lock_task_spec, sync_blocked, underlying
from agents_taskboard.db.events import append_event, notify_changed
from agents_taskboard.db.hook_events import enqueue_hook_event, enqueue_task_updated
from agents_taskboard.db.notices import enqueue_approval_notice, enqueue_decision_notice
from agents_taskboard.db.scope import scoped
from agents_taskboard.db.specs import (
    NotFound,
    approve_on_last_answer,
    lock_spec,
    notify_owner,
    record_spec_update,
    spec_key,
)
from agents_taskboard.db.tasks import BadCursor, task_key, task_url, touch_task

USER = Actor(kind="user")
_COLUMNS = (
    "d.id, d.task_id, d.asking_session, d.asking_slug, d.question, d.context, d.options,"
    " d.client_key, d.status, d.answer, d.note, d.created_at, d.answered_at,"
    " d.withdraw_reason, d.superseded_by, d.answered_elsewhere, d.superseded_by_task_id,"
    " d.kind, d.subject, d.expires_at, d.answered_via, d.answer_ref"
)
DEFAULT_APPROVAL_TTL_SECONDS = 259200
EXPIRE_BATCH = 100
APPROVAL_OPTIONS: list[dict[str, Any]] = [
    {"label": "Go", "description": None, "recommended": True},
    {"label": "No-go", "description": None, "recommended": False},
]
VERDICT_CHOICE = {"go": 0, "no_go": 1}
ApprovalResult = Literal["answered", "already_answered", "expired", "withdrawn", "not_found"]
_FROM = (
    "(SELECT x.*, s.task_id AS superseded_by_task_id FROM decisions x"
    " LEFT JOIN decisions s ON s.id = x.superseded_by) d"
)


def approval_url(public_url: str, decision_id: int) -> str:
    return f"{public_url}/approvals/{decision_id}"


@dataclass(frozen=True)
class Decision:
    id: int
    task_id: int
    asking_session: str
    asking_slug: str | None
    question: str
    context: str
    options: list[dict[str, Any]]
    client_key: str | None
    status: str
    answer: Any
    note: str | None
    created_at: datetime
    answered_at: datetime | None
    withdraw_reason: str | None
    superseded_by: int | None
    answered_elsewhere: str | None
    superseded_by_task_id: int | None
    kind: str
    subject: str | None
    expires_at: datetime | None
    answered_via: str | None
    answer_ref: str | None

    def as_json(self, public_url: str) -> dict[str, Any]:
        out = asdict(self)
        out.pop("client_key")
        key = task_key(out.pop("task_id"))
        out["task_key"] = key
        target = out.pop("superseded_by_task_id")
        out["superseded_by_task_key"] = None if target is None else task_key(target)
        out["url"] = (
            approval_url(public_url, self.id)
            if self.kind == "approval"
            else task_url(public_url, key)
        )
        return out


async def get_decision(
    conn: psycopg.AsyncConnection, actor: Actor, decision_id: int
) -> Decision | None:
    """The decision, or None when it is absent or its task is outside the actor's projects."""
    scope, scope_params = scoped(actor)
    cur = conn.cursor(row_factory=class_row(Decision))
    await cur.execute(
        f"SELECT {_COLUMNS} FROM {_FROM} JOIN tasks t ON t.id = d.task_id WHERE d.id = %s{scope}",
        (decision_id, *scope_params),
    )
    return await cur.fetchone()


async def ask_decision(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    task_id: int,
    question: str,
    context: str,
    options: list[dict[str, Any]],
    client_key: str | None,
    *,
    kind: str = "question",
    subject: str | None = None,
    ttl_seconds: int | None = None,
    answered: dict[str, Any] | None = None,
) -> tuple[Decision, bool]:
    """Insert an open decision; returns (decision, created). A replayed (task, asking session,
    client key) returns the existing decision. Raises NotFound for an absent task or one outside
    the actor's projects. `answered` (`answer`, `answer_ref`, `note`) records a decision already
    answered in chat: status answered, `answered_via` chat, a `decision_answered` event, and no
    notice (the asking session knows) and no spec auto-approve (the session approves itself)."""
    assert actor.session_id is not None
    async with conn.transaction():
        spec_id = await lock_task_spec(conn, task_id)
        await touch_task(conn, actor, task_id)
        cur = await conn.execute(
            "INSERT INTO decisions (task_id, asking_session, asking_slug, question, context,"
            " options, client_key, status, kind, subject, expires_at,"
            " answer, note, answered_at, answered_via, answer_ref)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
            " CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(secs => %s) END,"
            " %s, %s, CASE WHEN %s THEN now() END, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING id",
            (
                task_id,
                actor.session_id,
                actor.slug,
                question,
                context,
                Jsonb(options),
                client_key,
                "open" if answered is None else "answered",
                kind,
                subject,
                ttl_seconds,
                ttl_seconds,
                None if answered is None else Jsonb(answered["answer"]),
                None if answered is None else answered.get("note"),
                answered is not None,
                None if answered is None else "chat",
                None if answered is None else answered["answer_ref"],
            ),
        )
        row = await cur.fetchone()
        created = row is not None
        if row is None:
            cur = await conn.execute(
                "SELECT id FROM decisions"
                " WHERE task_id = %s AND asking_session = %s AND client_key = %s",
                (task_id, actor.session_id, client_key),
            )
            row = await cur.fetchone()
            assert row is not None
        decision_id = row[0]
        if created:
            detail: dict[str, Any] = {"decision_id": decision_id}
            if kind == "approval":
                detail["kind"] = "approval"
            await append_event(conn, task_id, actor, "decision_asked", detail)
            if answered is not None:
                await append_event(
                    conn, task_id, USER, "decision_answered", {"decision_id": decision_id}
                )
                await _enqueue_answered(conn, task_id)
            await notify_changed(conn, task_id)
            if spec_id is not None:
                await sync_blocked(conn, actor, spec_id)
        decision = await get_decision(conn, actor, decision_id)
        assert decision is not None
        return decision, created


async def withdraw_decision(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    decision_id: int,
    task_id: int,
    reason: str,
    superseded_by: int | None,
    answered_elsewhere: str | None,
) -> Decision | None:
    """Withdraw an open decision of the task asked by the actor's session (or by any session when
    the actor is a superleader), recording why and the outcome (exactly one of superseded_by and
    answered_elsewhere); None when no row matched (also when the task is outside the actor's
    projects)."""
    scope, scope_params = scoped(actor)
    async with conn.transaction():
        spec_id = await lock_task_spec(conn, task_id)
        cur = await conn.execute(
            "UPDATE decisions d SET status = 'withdrawn', withdraw_reason = %s,"
            " superseded_by = %s, answered_elsewhere = %s FROM tasks t"
            " WHERE d.id = %s AND d.task_id = %s AND d.status = 'open'"
            f" AND (d.asking_session = %s OR %s) AND t.id = d.task_id{scope}"
            " RETURNING d.task_id",
            (
                reason,
                superseded_by,
                answered_elsewhere,
                decision_id,
                task_id,
                actor.session_id,
                actor.is_superleader,
                *scope_params,
            ),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        task_id = row[0]
        await touch_task(conn, actor, task_id)
        detail: dict[str, Any] = {"decision_id": decision_id}
        if superseded_by is not None:
            detail["superseded_by"] = superseded_by
        await append_event(conn, task_id, actor, "decision_withdrawn", detail)
        await notify_changed(conn, task_id)
        if spec_id is not None:
            await sync_blocked(conn, actor, spec_id, owner_session=actor.session_id)
        return await get_decision(conn, actor, decision_id)


async def answer_decision(
    conn: psycopg.AsyncConnection,
    decision_id: int,
    answer: Any,
    note: str | None,
    *,
    via: str = "web",
    answer_ref: str | None = None,
) -> Decision | None:
    """Answer an open, unexpired decision as a user, once, recording the channel (`via`) and its
    reference. None when it was already answered, withdrawn or expired. Event, notice for the
    asking session (one per approval, folded per task for a question) and NOTIFY share the
    transaction. The answer recomputes the spec's block; the last answer on a blocked approved
    spec queues a start (S-140 Q8)."""
    async with conn.transaction():
        # lock order spec, decision, task: patch_spec and the step writes lock the spec first, and
        # two concurrent last answers serialise on the spec row (S-78)
        spec_id = await _decision_spec(conn, decision_id)
        locked = None
        if spec_id is not None:
            try:
                locked = await lock_spec(conn, USER, spec_id)
            except NotFound:
                locked = None
        cur = await conn.execute(
            "UPDATE decisions SET status = 'answered', answer = %s, note = %s, answered_at = now(),"
            " answered_via = %s, answer_ref = %s"
            " WHERE id = %s AND status = 'open' AND (expires_at IS NULL OR expires_at > now())"
            " RETURNING asking_session, task_id, kind",
            (Jsonb(answer), note, via, answer_ref, decision_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        asking_session, task_id, kind = row
        await touch_task(conn, USER, task_id)
        await append_event(conn, task_id, USER, "decision_answered", {"decision_id": decision_id})
        if kind == "approval":
            await enqueue_approval_notice(conn, task_id, asking_session, decision_id)
        else:
            await enqueue_decision_notice(conn, task_id, asking_session)
        await notify_changed(conn, task_id)
        await _enqueue_answered(conn, task_id)
        if locked is not None:
            go = kind == "question" or (isinstance(answer, dict) and answer.get("choice") == 0)
            if kind == "approval" and go:
                await clear_owner_action(conn, USER, task_id, decision_id)
            await _after_answer(conn, locked, task_id, decision_id, asking_session, answer, go=go)
        return await get_decision(conn, USER, decision_id)


async def _enqueue_answered(conn: psycopg.AsyncConnection, task_id: int) -> None:
    """Queue the `decision_answered` hook event for the task (and its spec, when linked)."""
    cur = await conn.execute("SELECT project, spec_id FROM tasks WHERE id = %s", (task_id,))
    project, spec_id = await cur.fetchone()
    await enqueue_hook_event(
        conn,
        "decision_answered",
        project,
        "user",
        spec=None if spec_id is None else spec_key(spec_id),
        task=task_key(task_id),
    )


_VERB = re.compile(r"\s*(archive|drop)", re.IGNORECASE | re.ASCII)


def _answer_verb(answer: Any) -> str | None:
    """`archive` when a chosen option's label starts with it; `drop` for any other answer whose
    label (else text) starts with archive or drop, which only skips the approval (S-264)."""
    if not isinstance(answer, dict):
        return None
    label = str(answer.get("label") or "").strip(" \t\r\n\f\v")
    chosen = label or str(answer.get("text") or "")
    match = _VERB.match(chosen)
    if match is None:
        return None
    return "archive" if label and match[1].lower() == "archive" else "drop"


async def _archive_on_answer(
    conn: psycopg.AsyncConnection, spec: dict[str, Any], decision_id: int
) -> bool:
    """Archive the locked draft or review spec the user answered "Archive ..." on and drop its
    open linked tasks, each event citing the decision. No start is queued (S-264)."""
    spec_id = spec["id"]
    old = underlying(spec["status"], spec["previous_status"])
    if old not in ("draft", "review"):
        return False
    await conn.execute(
        "UPDATE specs SET status = 'archived', previous_status = NULL, version = version + 1,"
        " updated_at = now() WHERE id = %s",
        (spec_id,),
    )
    cause = {"by": "decisions_answered", "decision_id": decision_id}
    cur = await conn.execute(
        "UPDATE tasks t SET status = 'dropped', version = version + 1, updated_at = now()"
        " FROM (SELECT id, status FROM tasks WHERE spec_id = %s"
        " AND status NOT IN ('done', 'dropped')"
        " ORDER BY id FOR UPDATE) o WHERE t.id = o.id RETURNING t.id, o.status, t.project",
        (spec_id,),
    )
    for task_id, was, project in sorted(await cur.fetchall()):
        await append_event(
            conn, task_id, USER, "status_changed", {"from": was, "to": "dropped", **cause}
        )
        await enqueue_task_updated(
            conn, USER.kind, USER.session_id, project, task_key(task_id), {"status"}
        )
        await notify_changed(conn, task_id)
    detail = {"fields": ["status"], "status": {"from": old, "to": "archived"}, **cause}
    await record_spec_update(conn, USER, spec_id, spec, detail, approved=False)
    return True


async def _after_answer(
    conn: psycopg.AsyncConnection,
    spec: dict[str, Any],
    task_id: int,
    decision_id: int,
    asking_session: str,
    answer: Any,
    *,
    go: bool,
) -> None:
    """S-78 approve on the last answered decision when it is a question or a Go approval (`go`),
    else recompute the block (an unblock to approved queues a start owned by the asking
    session); a No-go never approves, nor does an archive or drop answer (S-264)."""
    verb = _answer_verb(answer)
    if verb == "archive" and await _archive_on_answer(conn, spec, decision_id):
        return
    if go and verb is None and await approve_on_last_answer(conn, USER, spec, task_id, decision_id):
        return
    moved = await sync_blocked(conn, USER, spec["id"], owner_session=asking_session)
    if moved is not None and moved.to_status in ("approved", "in_progress"):
        return  # the queued start sends the spec prompt to the live hive (S-269 autostart)
    if (spec["assignee_session"] or spec["created_by_session"]) != asking_session:
        await notify_owner(conn, USER, spec)  # else the asker already gets the decision notice


async def _decision_spec(conn: psycopg.AsyncConnection, decision_id: int) -> int | None:
    """The spec worth locking for an open, unexpired decision (unlocked read): its task is linked
    to a live spec, else None. Rechecked under the lock. An expired one skips the lock, so its
    answer loses on the guard without waiting on a sweep that holds the spec."""
    cur = await conn.execute(
        "SELECT t.spec_id FROM decisions d JOIN tasks t ON t.id = d.task_id"
        " JOIN specs s ON s.id = t.spec_id"
        " WHERE d.id = %s AND d.status = 'open' AND (d.expires_at IS NULL OR d.expires_at > now())"
        " AND s.deleted_at IS NULL",
        (decision_id,),
    )
    row = await cur.fetchone()
    return None if row is None else row[0]


async def unanswerable_reason(
    conn: psycopg.AsyncConnection, decision_id: int
) -> Literal["already_answered", "expired", "withdrawn"]:
    """Why an answer's guarded UPDATE matched no row: `expired` for an expired row or one still
    open past its `expires_at`, `withdrawn`, else `already_answered`."""
    cur = await conn.execute(
        "SELECT status, expires_at IS NOT NULL AND expires_at <= now() FROM decisions"
        " WHERE id = %s",
        (decision_id,),
    )
    row = await cur.fetchone()
    status, past = row if row is not None else ("answered", False)
    if status == "expired" or (status == "open" and past):
        return "expired"
    if status == "withdrawn":
        return "withdrawn"
    return "already_answered"


async def expire_approvals(conn: psycopg.AsyncConnection, limit: int = EXPIRE_BATCH) -> int:
    """Flip up to `limit` open approvals past their `expires_at` to expired, in one transaction;
    each gets a `decision_expired` event, an approval notice for the asking session and a NOTIFY.
    Rows an answer holds locked are skipped (the answer wins or loses on its own guard), and so
    are approvals whose spec another transaction holds (an answer locks the spec first): they
    wait for the next sweep instead of blocking this one. Returns the number expired. The specs
    of the due approvals are locked first (spec before task) and their block recomputed."""
    async with conn.transaction():
        cur = await conn.execute(
            "SELECT s.id FROM specs s WHERE s.id IN (SELECT t.spec_id FROM decisions d"
            " JOIN tasks t ON t.id = d.task_id WHERE d.kind = 'approval' AND d.status = 'open'"
            " AND d.expires_at <= now()) ORDER BY s.id FOR UPDATE SKIP LOCKED"
        )
        spec_ids = [r[0] for r in await cur.fetchall()]
        cur = await conn.execute(
            "UPDATE decisions SET status = 'expired' WHERE id IN (SELECT d.id FROM decisions d"
            " JOIN tasks t ON t.id = d.task_id WHERE d.kind = 'approval' AND d.status = 'open'"
            " AND d.expires_at <= now() AND (t.spec_id IS NULL OR t.spec_id = ANY(%s))"
            " ORDER BY d.id LIMIT %s FOR UPDATE OF d SKIP LOCKED) AND status = 'open'"
            " RETURNING id, task_id, asking_session",
            (spec_ids, limit),
        )
        rows = await cur.fetchall()
        askers: dict[int, str] = {}
        for decision_id, task_id, asking_session in rows:
            spec_of = await conn.execute("SELECT spec_id FROM tasks WHERE id = %s", (task_id,))
            askers.setdefault((await spec_of.fetchone())[0], asking_session)
            await touch_task(conn, USER, task_id)
            await append_event(
                conn, task_id, USER, "decision_expired", {"decision_id": decision_id, "by": "sweep"}
            )
            await enqueue_approval_notice(conn, task_id, asking_session, decision_id)
            await notify_changed(conn, task_id)
        for spec_id in spec_ids:
            await sync_blocked(conn, USER, spec_id, owner_session=askers.get(spec_id))
        return len(rows)


async def approval_outcome(
    conn: psycopg.AsyncConnection, decision_id: int
) -> tuple[int, str, Any, str | None] | None:
    """(task_id, status, answer, note) of the decision; None when it is gone."""
    cur = await conn.execute(
        "SELECT task_id, status, answer, note FROM decisions WHERE id = %s", (decision_id,)
    )
    row = await cur.fetchone()
    return None if row is None else (row[0], row[1], row[2], row[3])


def verdict_answer(verdict: Literal["go", "no_go"]) -> dict[str, Any]:
    """The stored answer of an approval verdict: its Go / No-go `choice` and `label`."""
    choice = VERDICT_CHOICE[verdict]
    return {"choice": choice, "label": APPROVAL_OPTIONS[choice]["label"]}


async def answer_approval(
    conn: psycopg.AsyncConnection,
    decision_id: int,
    verdict: Literal["go", "no_go"],
    note: str | None,
    *,
    via: str,
    answer_ref: str | None,
) -> tuple[ApprovalResult, Decision | None]:
    """Answer an approval Go or No-go. `not_found` (no decision) when it is absent or not an
    approval; otherwise the decision as it stands after the attempt. The read and the answer share
    one transaction, which commits here when `conn` is idle (the batch route's per-item unit)."""
    async with conn.transaction():
        current = await get_decision(conn, USER, decision_id)
        if current is None or current.kind != "approval":
            return "not_found", None
        given = verdict_answer(verdict)
        decision = await answer_decision(
            conn, decision_id, given, note, via=via, answer_ref=answer_ref
        )
        if decision is not None:
            return "answered", decision
        reason = await unanswerable_reason(conn, decision_id)
        return reason, await get_decision(conn, USER, decision_id)


def chat_answered(options: list[dict[str, Any]], reply: Any) -> dict[str, Any] | None:
    """The `answered` argument of ask_decision for a chat reply (None without one): the option the
    answer names (`choice`, `label`), else free text."""
    if reply is None:
        return None
    given: dict[str, Any] = {"text": reply.answer}
    for index, option in enumerate(options):
        if option["label"] == reply.answer:
            given = {"choice": index, "label": reply.answer}
            break
    return {"answer": given, "answer_ref": reply.answer_ref, "note": reply.note}


def encode_approval_cursor(created_at: datetime, decision_id: int) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{decision_id}".encode()).decode()


def decode_approval_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        stamp, raw_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        created_at = datetime.fromisoformat(stamp)
        if created_at.tzinfo is None:
            raise ValueError
        decision_id = int(raw_id)
        if not 1 <= decision_id <= 2**63 - 1:
            raise ValueError
        return created_at, decision_id
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise BadCursor("invalid cursor") from None


async def list_approvals(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    *,
    status: str,
    session: str | None,
    project: str | None,
    limit: int,
    cursor: str | None = None,
) -> tuple[list[tuple[Decision, str, str]], str | None]:
    """Approvals (never questions) on the actor's tasks as (decision, task title, task project)
    plus the cursor of the next page. `open` also requires an unexpired `expires_at` and lists
    soonest expiry first (no paging: a cursor is rejected). `closed` is every approval that is not
    live-open (answered, withdrawn, expired and open past expiry); `all` is no status filter. Every
    other status than `open` lists newest first (created_at, id descending) and pages by keyset."""
    scope, params = scoped(actor)
    where = f"d.kind = 'approval'{scope}"
    if status == "open":
        if cursor is not None:
            raise BadCursor("cursor is not supported for status=open")
        where += " AND d.status = 'open' AND d.expires_at > now()"
        order = "d.expires_at, d.id"
    else:
        if status == "closed":
            where += " AND (d.status <> 'open' OR d.expires_at <= now())"
        elif status != "all":
            where += " AND d.status = %s"
            params.append(status)
        if cursor is not None:
            where += " AND (d.created_at, d.id) < (%s, %s)"
            params.extend(decode_approval_cursor(cursor))
        order = "d.created_at DESC, d.id DESC"
    if session is not None:
        where += " AND d.asking_session = %s"
        params.append(session)
    if project is not None:
        where += " AND t.project = %s"
        params.append(project)
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        f"SELECT {_COLUMNS}, t.title AS task_title, t.project AS task_project"
        f" FROM {_FROM} JOIN tasks t ON t.id = d.task_id WHERE {where}"
        f" ORDER BY {order} LIMIT %s",
        (*params, limit + 1),
    )
    out = []
    for row in await cur.fetchall():
        title, proj = row.pop("task_title"), row.pop("task_project")
        out.append((Decision(**row), title, proj))
    next_cursor = None
    if len(out) > limit:
        out = out[:limit]
        last = out[-1][0]
        next_cursor = encode_approval_cursor(last.created_at, last.id)
    return out, next_cursor
