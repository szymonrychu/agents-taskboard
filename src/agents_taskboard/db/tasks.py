"""Task persistence: idempotent create, versioned patch, comments, filtered listing and the
hydrated read model. Every mutation appends its events and NOTIFYs in one transaction."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.blocked import OWNER_ACTION_LABEL, sync_blocked
from agents_taskboard.db.events import append_event, notify_changed
from agents_taskboard.db.hook_events import enqueue_task_updated
from agents_taskboard.db.scope import scoped
from agents_taskboard.db.specs import check_body, spec_key

ACTIVE = ("idea", "open", "in_progress")
_KEY = re.compile(r"T-([1-9][0-9]{0,17})")
PATCH_FIELDS = (
    "title",
    "body",
    "status",
    "labels",
    "assignee_session",
    "project",
    "spec_id",
    "refs",
    "model",
)
STEP_BODY_CAP = 32 * 1024


class NotFound(Exception):
    pass


class SpecMoved(Exception):
    """The spec named for the task changed project after it was looked up."""


class SpecRequired(Exception):
    """A project move of a task with a spec, without a new spec, or a spec-less task made open
    or in progress without getting a spec."""


class SpecGone(Exception):
    """The spec named for the task was deleted after it was looked up."""


class StaleVersion(Exception):
    pass


class BadCursor(ValueError):
    pass


@dataclass(frozen=True)
class NewTask:
    title: str
    body: str
    kind: str
    status: str
    labels: list[str]
    assignee_session: str | None
    client_key: str | None
    project: str
    spec_id: int | None = None


def parse_key(key: str) -> int | None:
    match = _KEY.fullmatch(key)
    return int(match.group(1)) if match else None


def task_key(task_id: int) -> str:
    return f"T-{task_id}"


def task_url(public_url: str, key: str) -> str:
    return f"{public_url}/tasks/{key}"


async def _guard_spec(
    conn: psycopg.AsyncConnection, query: Any, params: tuple, spec_id: int | None, project: str
) -> Any:
    """Run a statement that sets `spec_id`. The spec row is share-locked first, so a concurrent
    delete (which holds it FOR UPDATE) serialises with the write: a deleted spec is SpecGone. The
    composite FK (spec_id, project) fails when the spec moved project, which is SpecMoved."""
    if spec_id is not None:
        cur = await conn.execute(
            "SELECT 1 FROM specs WHERE id = %s AND deleted_at IS NULL FOR SHARE", (spec_id,)
        )
        if await cur.fetchone() is None:
            raise SpecGone
    try:
        async with conn.transaction():
            return await conn.execute(query, params)
    except psycopg.errors.ForeignKeyViolation:
        raise SpecMoved from None


async def create_task(
    conn: psycopg.AsyncConnection, actor: Actor, new: NewTask
) -> tuple[int, bool]:
    """Insert a task; returns (id, created). A replayed (creator, client_key) returns the
    existing id with created False."""
    async with conn.transaction():
        if new.client_key is not None and actor.session_id is None:
            # The unique index cannot dedupe NULL creators, so users serialise per key.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (new.client_key,))
            cur = await conn.execute(
                "SELECT id FROM tasks WHERE created_by_session IS NULL AND client_key = %s",
                (new.client_key,),
            )
            existing = await cur.fetchone()
            if existing:
                return existing[0], False
        cur = await _guard_spec(
            conn,
            "INSERT INTO tasks (title, body, kind, status, labels, assignee_session,"
            " created_by_kind, created_by_session, created_by_slug, client_key, project, spec_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            # the arbiter is named: ON CONFLICT cannot use the deferrable (spec_id, step) key
            " ON CONFLICT (created_by_session, client_key) WHERE client_key IS NOT NULL"
            " DO NOTHING RETURNING id",
            (
                new.title,
                new.body,
                new.kind,
                new.status,
                new.labels,
                new.assignee_session,
                actor.kind,
                actor.session_id,
                actor.slug,
                new.client_key,
                new.project,
                new.spec_id,
            ),
            new.spec_id,
            new.project,
        )
        row = await cur.fetchone()
        if row is None:
            cur = await conn.execute(
                "SELECT id FROM tasks WHERE created_by_session = %s AND client_key = %s",
                (actor.session_id, new.client_key),
            )
            existing = await cur.fetchone()
            assert existing is not None
            return existing[0], False
        task_id = row[0]
        await append_event(
            conn, task_id, actor, "created", {"kind": new.kind, "status": new.status}
        )
        if new.labels:
            await append_event(conn, task_id, actor, "label_added", {"labels": new.labels})
        await notify_changed(conn, task_id)
        return task_id, True


async def _lock_specs_of(
    conn: psycopg.AsyncConnection, task_id: int, new_spec_id: int | None
) -> list[int]:
    """Row-lock, in id order and before the task itself, the spec the task is in and the one it
    may move to: spec then task is the lock order of every step-set write and decision answer, a
    step leaving the spec renumbers the others, and both specs recompute their block (S-140).
    A concurrent move of the task fails its version check."""
    cur = await conn.execute("SELECT spec_id FROM tasks WHERE id = %s", (task_id,))
    row = await cur.fetchone()
    ids = sorted({i for i in (row[0] if row else None, new_spec_id) if i is not None})
    for spec_id in ids:
        await conn.execute("SELECT 1 FROM specs WHERE id = %s FOR UPDATE", (spec_id,))
    return ids


def _require_spec(row: dict[str, Any], changes: dict[str, Any], changed: dict[str, Any]) -> None:
    """Raise SpecRequired for a move that leaves the spec (only the spec's own move, the FK
    cascade, keeps the link) and for a spec-less task made open or in progress without a spec;
    rows from before every task needed a spec may still close or go back to idea."""
    if "project" in changed and "spec_id" not in changes and row["spec_id"] is not None:
        raise SpecRequired("a project move needs a new spec")
    if (
        changed.get("status") in ("open", "in_progress")
        and row["spec_id"] is None
        and changes.get("spec_id") is None
    ):
        raise SpecRequired("a task needs a spec before it can be open or in progress")


async def _sync_owner_action(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    task_id: int,
    row: dict[str, Any],
    changed: dict[str, Any],
) -> None:
    """Record the label events of a labels change and re-sync the spec's blocked state when the
    owner-action label flipped on a task that stays in its spec."""
    old, new = row["labels"], changed["labels"]
    added = [lab for lab in new if lab not in old]
    removed = [lab for lab in old if lab not in new]
    if added:
        await append_event(conn, task_id, actor, "label_added", {"labels": added})
    if removed:
        await append_event(
            conn, task_id, actor, "labels_changed", {"labels": new, "removed": removed}
        )
    if (
        row["spec_id"] is not None
        and "spec_id" not in changed
        and (OWNER_ACTION_LABEL in old) != (OWNER_ACTION_LABEL in new)
    ):
        await sync_blocked(conn, actor, row["spec_id"], owner_session=None)


async def patch_task(  # noqa: C901, PLR0912
    conn: psycopg.AsyncConnection,
    actor: Actor,
    task_id: int,
    version: int,
    changes: dict[str, Any],
) -> bool:
    """Apply `changes` (keys of PATCH_FIELDS) if `version` is current; returns whether anything
    changed. The body of a plan step is capped at 32 KiB (`specs.TooLarge`). Raises NotFound
    (also outside the actor's projects) or StaleVersion."""
    scope, scope_params = scoped(actor)
    async with conn.transaction():
        specs: list[int] = []
        if "spec_id" in changes or "project" in changes or "labels" in changes:
            specs = await _lock_specs_of(conn, task_id, changes.get("spec_id"))
        cur = await conn.cursor(row_factory=dict_row).execute(
            "SELECT version, title, body, status, labels, assignee_session, project, spec_id,"
            f" step, refs, model FROM tasks t WHERE t.id = %s{scope} FOR UPDATE",
            (task_id, *scope_params),
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFound
        if row["version"] != version:
            raise StaleVersion
        changed = {k: v for k, v in changes.items() if row[k] != v}
        _require_spec(row, changes, changed)
        if not changed:
            return False
        if "body" in changed and row["step"] is not None:
            check_body(changed["body"], STEP_BODY_CAP)
        left_plan = "spec_id" in changed and row["step"] is not None
        if left_plan:
            # a step leaving its spec loses its number, plan client key and dependencies
            changed |= {"step": None, "client_key": None}
            await conn.execute(
                "DELETE FROM task_deps WHERE task_id = %s OR depends_on = %s", (task_id, task_id)
            )
        assignments = [sql.SQL("{} = %s").format(sql.Identifier(k)) for k in changed]
        cur = await _guard_spec(
            conn,
            sql.SQL(
                "UPDATE tasks SET {}, version = version + 1, updated_at = now()"
                " WHERE id = %s AND version = %s RETURNING id"
            ).format(sql.SQL(", ").join(assignments)),
            (*(Jsonb(v) if k == "refs" else v for k, v in changed.items()), task_id, version),
            changed.get("spec_id"),
            changed.get("project", row["project"]),
        )
        if await cur.fetchone() is None:
            raise StaleVersion
        plain = [k for k in ("title", "body", "assignee_session", "refs", "model") if k in changed]
        if plain:
            await append_event(conn, task_id, actor, "updated", {"fields": plain})
        if left_plan:
            await append_event(conn, task_id, actor, "step_removed", {"step": row["step"]})
            # imported here: the steps repository builds on this module
            from agents_taskboard.db.steps import close_gap

            await close_gap(conn, actor, row["spec_id"], task_id, row["step"])
        if "spec_id" in changed:
            await append_event(
                conn,
                task_id,
                actor,
                "spec_set",
                {
                    "from": None if row["spec_id"] is None else spec_key(row["spec_id"]),
                    "to": None if changed["spec_id"] is None else spec_key(changed["spec_id"]),
                },
            )
            for spec_id in specs:
                await sync_blocked(conn, actor, spec_id, owner_session=actor.session_id)
        if "project" in changed:
            await append_event(
                conn,
                task_id,
                actor,
                "project_changed",
                {"from": row["project"], "to": changed["project"]},
            )
        if "status" in changed:
            await append_event(
                conn,
                task_id,
                actor,
                "status_changed",
                {"from": row["status"], "to": changed["status"]},
            )
        if "labels" in changed:
            await _sync_owner_action(conn, actor, task_id, row, changed)
        await enqueue_task_updated(
            conn,
            actor.kind,
            actor.session_id,
            changed.get("project", row["project"]),
            task_key(task_id),
            changed,
        )
        await notify_changed(conn, task_id)
        return True


async def touch_task(conn: psycopg.AsyncConnection, actor: Actor, task_id: int) -> str:
    """Bump updated_at (this also row-locks the task) and return the task's project; NotFound
    when it is absent or outside the actor's projects."""
    scope, scope_params = scoped(actor)
    cur = await conn.execute(
        f"UPDATE tasks t SET updated_at = now() WHERE t.id = %s{scope} RETURNING t.project",
        (task_id, *scope_params),
    )
    row = await cur.fetchone()
    if row is None:
        raise NotFound
    return row[0]


async def add_comment(conn: psycopg.AsyncConnection, actor: Actor, task_id: int, body: str) -> None:
    async with conn.transaction():
        project = await touch_task(conn, actor, task_id)
        cur = await conn.execute(
            "INSERT INTO comments (task_id, author_kind, author_session, author_slug, body)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (task_id, actor.kind, actor.session_id, actor.slug, body),
        )
        comment_id = (await cur.fetchone())[0]
        await append_event(conn, task_id, actor, "comment_added", {"comment_id": comment_id})
        await enqueue_task_updated(
            conn, actor.kind, actor.session_id, project, task_key(task_id), {"comment"}
        )
        await notify_changed(conn, task_id)


def encode_cursor(blocked: bool, task_id: int) -> str:
    return base64.urlsafe_b64encode(f"{int(blocked)}:{task_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[bool, int]:
    try:
        blocked, task_id = base64.urlsafe_b64decode(cursor.encode()).decode().split(":")
        if blocked not in ("0", "1"):
            raise ValueError
        return blocked == "1", int(task_id)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise BadCursor("invalid cursor") from None


_OPEN_DECISION = "EXISTS (SELECT 1 FROM decisions d WHERE d.task_id = t.id AND d.status = 'open')"


async def list_task_ids(  # noqa: C901
    conn: psycopg.AsyncConnection,
    actor: Actor,
    *,
    project: str | None = None,
    status: str = "active",
    session: str | None = None,
    waiting: bool | None = None,
    labels: list[str] | None = None,
    spec_id: int | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> tuple[list[int], str | None]:
    """Task ids, blocked first then newest first, plus the cursor of the next page.

    `session` matches tasks the session is assignee of, creator of, or asked a decision on
    (open or not); `waiting` keeps tasks with an open decision (asked by `session` when given).
    Only tasks of the actor's projects are listed, also when paging with any cursor.
    """
    scope, scope_params = scoped(actor)
    where: list[str] = ["TRUE" + scope]
    params: list[Any] = [*scope_params]
    if project is not None:
        where.append("t.project = %s")
        params.append(project)
    if status == "active":
        where.append("t.status = ANY(%s)")
        params.append(list(ACTIVE))
    elif status != "all":
        where.append("t.status = %s")
        params.append(status)
    if session is not None:
        where.append(
            "(t.assignee_session = %s OR t.created_by_session = %s OR EXISTS ("
            "SELECT 1 FROM decisions d WHERE d.task_id = t.id AND d.asking_session = %s))"
        )
        params += [session, session, session]
    if waiting:
        if session is None:
            where.append(_OPEN_DECISION)
        else:
            where.append(
                "EXISTS (SELECT 1 FROM decisions d WHERE d.task_id = t.id"
                " AND d.status = 'open' AND d.asking_session = %s)"
            )
            params.append(session)
    if labels:
        where.append("t.labels && %s::text[]")
        params.append(labels)
    if spec_id is not None:
        where.append("t.spec_id = %s")
        params.append(spec_id)
    outer = ""
    if cursor is not None:
        blocked, last_id = decode_cursor(cursor)
        outer = "WHERE (s.blocked, s.id) < (%s, %s)"
        outer_params = [blocked, last_id]
    else:
        outer_params = []
    query = (
        f"SELECT s.id, s.blocked FROM (SELECT t.id, {_OPEN_DECISION} AS blocked FROM tasks t"
        f" WHERE {' AND '.join(where)}) s {outer}"
        " ORDER BY s.blocked DESC, s.id DESC LIMIT %s"
    )
    cur = await conn.execute(query, (*params, *outer_params, limit + 1))
    rows = await cur.fetchall()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1][1], rows[-1][0])
    return [r[0] for r in rows], next_cursor


@dataclass(frozen=True)
class Window:
    """Newest-N window of a task's events and comments; None means no limit or no cursor.
    ``*_before`` keeps only items with a smaller id (paging back)."""

    events_limit: int | None = None
    events_before: int | None = None
    comments_limit: int | None = None
    comments_before: int | None = None


NO_WINDOW = Window()


def _child_query(
    table: str, columns: str, limit: int | None, before: int | None
) -> tuple[str, tuple]:
    """Rows of one child table for the task ids (first parameter), oldest first; with a limit
    only the newest ``limit`` per task."""
    where = "task_id = ANY(%s)" + (" AND id < %s" if before is not None else "")
    extra: tuple = (before,) if before is not None else ()
    if limit is None:
        return f"SELECT {columns} FROM {table} WHERE {where} ORDER BY id", extra
    return (
        f"SELECT {columns} FROM (SELECT {columns}, row_number() OVER"
        f" (PARTITION BY task_id ORDER BY id DESC) AS rn FROM {table} WHERE {where}) w"
        " WHERE rn <= %s ORDER BY id",
        (*extra, limit),
    )


async def _rows(
    conn: psycopg.AsyncConnection, query: str, ids: list[int], extra: tuple = ()
) -> list[dict]:
    cur = await conn.cursor(row_factory=dict_row).execute(query, (ids, *extra))
    return await cur.fetchall()


async def load_tasks(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    ids: list[int],
    public_url: str,
    window: Window = NO_WINDOW,
) -> list[dict[str, Any]]:
    """The task JSON for `ids`, in that order (missing ids and tasks outside the actor's
    projects are skipped). `window` shapes the comments and events lists only;
    `comments_total` and `events_total` count every item."""
    scope, scope_params = scoped(actor)
    tasks = {
        r["id"]: r
        for r in await _rows(
            conn,
            "SELECT id, project, spec_id, step, title, body, kind, status, labels,"
            " assignee_session, refs, model, version, created_at, updated_at FROM tasks t"
            f" WHERE id = ANY(%s){scope}",
            ids,
            tuple(scope_params),
        )
    }
    ids = [i for i in ids if i in tasks]
    if not ids:
        return []
    children: dict[str, dict[int, list[dict]]] = {}
    for name, query, *rest in (
        (
            "deps",
            "SELECT d.task_id, d.depends_on FROM task_deps d JOIN tasks p ON p.id = d.depends_on"
            " WHERE d.task_id = ANY(%s) ORDER BY p.step NULLS LAST, p.id",
        ),
        (
            "todo",
            "SELECT id, task_id, text, status, position FROM todo_items"
            " WHERE task_id = ANY(%s) ORDER BY position, id",
        ),
        (
            "decisions",
            "SELECT d.id, d.task_id, d.asking_session, d.asking_slug, d.question, d.context,"
            " d.options, d.status, d.answer, d.note, d.created_at, d.answered_at,"
            " d.withdraw_reason, d.superseded_by, d.answered_elsewhere,"
            " d.kind, d.subject, d.expires_at, d.answered_via, d.answer_ref,"
            " s.task_id AS superseded_by_task_id FROM decisions d"
            " LEFT JOIN decisions s ON s.id = d.superseded_by"
            " WHERE d.task_id = ANY(%s) ORDER BY d.id",
        ),
        (
            "comments",
            *_child_query(
                "comments",
                "id, task_id, author_kind, author_session, author_slug, body, created_at",
                window.comments_limit,
                window.comments_before,
            ),
        ),
        (
            "events",
            *_child_query(
                "events",
                "id, task_id, actor_kind, actor_session, actor_slug, kind, detail, at",
                window.events_limit,
                window.events_before,
            ),
        ),
    ):
        grouped: dict[int, list[dict]] = {}
        for row in await _rows(conn, query, ids, *rest):
            grouped.setdefault(row.pop("task_id"), []).append(row)
        children[name] = grouped
    totals: dict[str, dict[int, int]] = {}
    for table in ("comments", "events"):
        cur = await conn.execute(
            f"SELECT task_id, count(*) FROM {table} WHERE task_id = ANY(%s) GROUP BY task_id",
            (ids,),
        )
        totals[table] = {task_id: n for task_id, n in await cur.fetchall()}
    out = []
    for task_id in ids:
        task = tasks.get(task_id)
        if task is None:
            continue
        decisions = children["decisions"].get(task_id, [])
        waiting: dict[str, str | None] = {}
        open_count = 0
        for d in decisions:
            target = d.pop("superseded_by_task_id")
            d["superseded_by_task_key"] = None if target is None else task_key(target)
            if d["status"] == "open":
                open_count += 1
                waiting.setdefault(d["asking_session"], d["asking_slug"])
        key = task_key(task_id)
        task.pop("id")
        spec_id = task.pop("spec_id")
        out.append(
            {
                "key": key,
                **task,
                "spec": None if spec_id is None else spec_key(spec_id),
                "depends_on": [
                    task_key(d["depends_on"]) for d in children["deps"].get(task_id, [])
                ],
                "blocked": open_count > 0,
                "open_decisions": open_count,
                "waiting_sessions": [
                    {"session_id": s, "slug": slug} for s, slug in waiting.items()
                ],
                "todo": children["todo"].get(task_id, []),
                "decisions": decisions,
                "comments": children["comments"].get(task_id, []),
                "comments_total": totals["comments"].get(task_id, 0),
                "events": children["events"].get(task_id, []),
                "events_total": totals["events"].get(task_id, 0),
                "url": task_url(public_url, key),
            }
        )
    return out
