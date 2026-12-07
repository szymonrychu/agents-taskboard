"""Spec persistence (base design 3.5, 3.9): a spec is a named bundle of markdown documents with a
linear, immutable version history per document.

Every write to one spec runs under `SELECT ... FOR UPDATE` on the spec row, so writes to a spec
are serialised; a document write names the version it edited (`base_version`, 0 for a new
document) and loses with `StaleVersion(current)` when another write came first. Each write
appends exactly one event (with `spec_id` and the spec's project) and NOTIFYs `spec_changed` in
the same transaction.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.blocked import OPEN_ON_SPEC, sync_blocked, underlying
from agents_taskboard.db.events import (
    append_event,
    append_spec_event,
    notify_changed,
    notify_spec_changed,
)
from agents_taskboard.db.hook_events import enqueue_hook_event
from agents_taskboard.db.notices import enqueue_spec_notice
from agents_taskboard.db.scope import scoped

_KEY = re.compile(r"S-([1-9][0-9]{0,17})")
PATH = re.compile(r"[a-z0-9][a-z0-9._/-]{0,119}\.md")
BODY_CAP = 192 * 1024
MAX_DOCUMENTS = 50
MAX_SOURCES = 20
NOTE_CAP = 500


class NotFound(Exception):
    pass


class NameTaken(Exception):
    pass


class StaleVersion(Exception):
    def __init__(self, current_version: int) -> None:
        super().__init__(f"current version is {current_version}")
        self.current_version = current_version


class TooLarge(Exception):
    pass


class InvalidPath(ValueError):
    pass


class InvalidRequest(ValueError):
    pass


class TooManyDocuments(Exception):
    pass


def spec_key(spec_id: int) -> str:
    return f"S-{spec_id}"


def parse_spec_key(key: str) -> int | None:
    match = _KEY.fullmatch(key)
    return int(match.group(1)) if match else None


def check_path(path: str) -> None:
    if not PATH.fullmatch(path) or ".." in path:
        raise InvalidPath(f"invalid document path {path!r}")


def check_body(body: str | None, cap: int = BODY_CAP) -> None:
    if body is None:
        return
    try:
        size = len(body.encode())
    except UnicodeEncodeError:
        raise InvalidRequest("body is not valid UTF-8 text") from None
    if size > cap:
        raise TooLarge(f"over {cap} bytes")


def _check_version_input(note: str | None, sources: list) -> None:
    if note is not None and len(note) > NOTE_CAP:
        raise InvalidRequest(f"note is longer than {NOTE_CAP}")
    if len(sources) > MAX_SOURCES:
        raise InvalidRequest(f"more than {MAX_SOURCES} sources")


def _by(prefix: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """Pop `<prefix>_kind/_session/_slug` into one actor object (None when kind is null)."""
    kind = row.pop(f"{prefix}_kind")
    session = row.pop(f"{prefix}_session")
    slug = row.pop(f"{prefix}_slug")
    return None if kind is None else {"kind": kind, "session": session, "slug": slug}


_SPEC_COLUMNS = (
    "s.id, s.project, s.name, s.title, s.status, s.labels, s.assignee_session,"
    " s.assignee_slug, s.created_by_kind, s.created_by_session, s.created_by_slug, s.version,"
    " s.created_at, s.updated_at, s.preset_id, s.previous_status,"
    " (SELECT count(*) FROM decisions d JOIN tasks t ON t.id = d.task_id"
    "  WHERE t.spec_id = s.id AND d.status = 'open' AND d.kind = 'question') AS open_questions,"
    " (SELECT count(*) FROM decisions d JOIN tasks t ON t.id = d.task_id"
    "  WHERE t.spec_id = s.id AND d.status = 'open' AND d.kind = 'approval')"
    " AS pending_approvals"
)
_VERSION_COLUMNS = (
    "v.path, v.version, v.sha256, v.size, v.note, v.sources, v.created_by_kind,"
    " v.created_by_session, v.created_by_slug, v.created_at"
)


START_FIELDS = (
    "id",
    "ordinal",
    "status",
    "mode",
    "project",
    "position",
    "hold_reason",
    "slug",
    "session_id",
    "error",
    "created_at",
    "updated_at",
)


def spec_row_json(row: dict[str, Any]) -> dict[str, Any]:
    """The summary JSON of one spec row (no documents)."""
    row = dict(row)
    spec_id = row.pop("id")
    created_by = _by("created_by", row)
    return {"key": spec_key(spec_id), **row, "created_by": created_by}


def version_json(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    return {**row, "created_by": _by("created_by", row)}


async def _spec_rows(
    conn: psycopg.AsyncConnection, where: str, params: tuple
) -> list[dict[str, Any]]:
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT {_SPEC_COLUMNS} FROM specs s WHERE s.deleted_at IS NULL AND {where}", params
    )
    return await cur.fetchall()


async def get_spec(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int
) -> dict[str, Any] | None:
    """The spec with its current documents, linked task keys and open comment count; None when
    absent, deleted or outside the actor's projects."""
    scope, params = scoped(actor, "s.project")
    rows = await _spec_rows(conn, f"s.id = %s{scope}", (spec_id, *params))
    if not rows:
        return None
    spec = spec_row_json(rows[0])
    spec["documents"] = [
        {k: d[k] for k in ("path", "version", "size", "sha256", "created_by")}
        | {"updated_at": d["created_at"]}
        for d in await list_documents(conn, spec_id)
    ]
    cur = await conn.execute("SELECT id FROM tasks WHERE spec_id = %s ORDER BY id", (spec_id,))
    spec["tasks"] = [f"T-{r[0]}" for r in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT count(*) FROM spec_comments WHERE spec_id = %s AND resolved_at IS NULL",
        (spec_id,),
    )
    spec["open_comments"] = (await cur.fetchone())[0]
    from agents_taskboard.db.spec_starts import starts_of_spec  # spec_starts imports this module

    spec["starts"] = [
        {k: row[k] for k in START_FIELDS} for row in await starts_of_spec(conn, spec_id)
    ]
    return spec


async def _notify_owner(conn: psycopg.AsyncConnection, actor: Actor, spec: dict[str, Any]) -> None:
    """A user's change notifies the spec's assignee session, else its creating session (none
    for a spec created by the user and not assigned). An agent's own change notifies nobody."""
    if actor.kind != "user":
        return
    target = spec["assignee_session"] or spec["created_by_session"]
    if target is not None:
        await enqueue_spec_notice(conn, spec["id"], target)


async def spec_owner(
    conn: psycopg.AsyncConnection,
    spec_id: int,
    assignee_session: str | None,
    created_by_session: str | None,
) -> str | None:
    """The session that owns the spec: its assignee, else its creating session, else the
    assignee of its gate task; None for a user-created spec nobody holds."""
    if assignee_session is not None:
        return assignee_session
    if created_by_session is not None:
        return created_by_session
    from agents_taskboard.db.steps import gate_task_id

    gate_id = await gate_task_id(conn, spec_id)
    if gate_id is None:
        return None
    cur = await conn.execute("SELECT assignee_session FROM tasks WHERE id = %s", (gate_id,))
    row = await cur.fetchone()
    return row[0] if row else None


async def clear_assignee(conn: psycopg.AsyncConnection, spec_id: int, owner: str) -> None:
    """Clear the spec assignee when it still names `owner` (a session that ended)."""
    await conn.execute(
        "UPDATE specs SET assignee_session = NULL, assignee_slug = NULL"
        " WHERE id = %s AND assignee_session = %s",
        (spec_id, owner),
    )


async def lock_spec(conn: psycopg.AsyncConnection, actor: Actor, spec_id: int) -> dict[str, Any]:
    """Row-lock the live spec within the actor's scope; NotFound otherwise."""
    scope, params = scoped(actor, "s.project")
    cur = await conn.cursor(row_factory=dict_row).execute(
        "SELECT s.id, s.project, s.status, s.previous_status, s.version, s.steps_version,"
        " s.assignee_session, s.created_by_session FROM specs s"
        f" WHERE s.id = %s AND s.deleted_at IS NULL{scope} FOR UPDATE",
        (spec_id, *params),
    )
    row = await cur.fetchone()
    if row is None:
        raise NotFound
    return row


async def _insert_version(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    path: str,
    version: int,
    body: str | None,
    note: str | None,
    sources: list,
    client_key: str | None,
) -> dict[str, Any]:
    encoded = None if body is None else body.encode()
    cur = await conn.cursor(row_factory=dict_row).execute(
        "INSERT INTO spec_versions AS v (spec_id, path, version, body, sha256, size, note,"
        " sources, created_by_kind, created_by_session, created_by_slug, client_key)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        f" RETURNING {_VERSION_COLUMNS}",
        (
            spec_id,
            path,
            version,
            body,
            None if encoded is None else hashlib.sha256(encoded).hexdigest(),
            None if encoded is None else len(encoded),
            note,
            Jsonb(sources),
            actor.kind,
            actor.session_id,
            actor.slug,
            client_key,
        ),
    )
    return version_json(await cur.fetchone())


async def create_spec(  # noqa: C901
    conn: psycopg.AsyncConnection,
    actor: Actor,
    *,
    project: str,
    name: str,
    title: str,
    labels: list[str],
    client_key: str | None,
    docs: list[dict[str, Any]],
    preset_id: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a spec with its first documents (each at version 1); returns (spec, created). A
    replayed (creator, client_key) returns the stored spec with created False. Raises NameTaken,
    InvalidPath, TooLarge, TooManyDocuments, InvalidRequest."""
    if len(docs) > MAX_DOCUMENTS:
        raise TooManyDocuments
    paths = [d["path"] for d in docs]
    if len(set(paths)) != len(paths):
        raise InvalidRequest("duplicate document path")
    for doc in docs:
        check_path(doc["path"])
        if doc.get("body") is None:
            raise InvalidRequest("a new document needs a body")
        check_body(doc["body"])
        _check_version_input(doc.get("note"), doc.get("sources") or [])
    async with conn.transaction():
        if client_key is not None:
            existing = await _replayed_spec(conn, actor, client_key)
            if existing is not None:
                spec = await get_spec(conn, actor, existing)
                if spec is None:
                    raise NotFound
                return spec, False
        cur = await conn.execute(
            "INSERT INTO specs (project, name, title, labels, created_by_kind,"
            " created_by_session, created_by_slug, client_key, preset_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            (
                project,
                name,
                title,
                labels,
                actor.kind,
                actor.session_id,
                actor.slug,
                client_key,
                preset_id,
            ),
        )
        row = await cur.fetchone()
        if row is None:
            if client_key is not None:
                existing = await _replayed_spec(conn, actor, client_key)
                if existing is not None:
                    spec = await get_spec(conn, actor, existing)
                    if spec is None:
                        raise NotFound
                    return spec, False
            raise NameTaken
        spec_id = row[0]
        for doc in docs:
            await _insert_version(
                conn,
                actor,
                spec_id,
                doc["path"],
                1,
                doc["body"],
                doc.get("note"),
                doc.get("sources") or [],
                None,
            )
        await append_spec_event(conn, spec_id, actor, "spec_created", {"paths": paths})
        await enqueue_hook_event(conn, "spec_created", project, actor.kind, spec=spec_key(spec_id))
        await notify_spec_changed(conn, spec_id)
        spec = await get_spec(conn, Actor(kind=actor.kind), spec_id)
        assert spec is not None
        return spec, True


async def has_replay(conn: psycopg.AsyncConnection, actor: Actor, client_key: str) -> bool:
    """True when this actor already created a spec with `client_key` (a short read)."""
    async with conn.transaction():
        return await _replayed_spec(conn, actor, client_key) is not None


async def _replayed_spec(
    conn: psycopg.AsyncConnection, actor: Actor, client_key: str
) -> int | None:
    """The id of the spec this actor already created with `client_key`. Users have no session
    and the unique index treats NULLs as distinct, so user creates serialise per key."""
    if actor.session_id is None:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('spec:' || %s))", (client_key,))
        cur = await conn.execute(
            "SELECT id FROM specs WHERE created_by_session IS NULL AND client_key = %s",
            (client_key,),
        )
    else:
        cur = await conn.execute(
            "SELECT id FROM specs WHERE created_by_session = %s AND client_key = %s",
            (actor.session_id, client_key),
        )
    row = await cur.fetchone()
    return row[0] if row else None


async def _current(conn: psycopg.AsyncConnection, spec_id: int, path: str) -> tuple[int, bool]:
    """(current version, live) of one document: (0, False) when it never existed; live is
    False for a removal tombstone."""
    cur = await conn.execute(
        "SELECT version, body IS NOT NULL FROM spec_versions WHERE spec_id = %s AND path = %s"
        " ORDER BY version DESC LIMIT 1",
        (spec_id, path),
    )
    row = await cur.fetchone()
    return (row[0], row[1]) if row else (0, False)


async def _live_count(conn: psycopg.AsyncConnection, spec_id: int) -> int:
    cur = await conn.execute(
        "SELECT count(*) FROM (SELECT DISTINCT ON (path) body FROM spec_versions"
        " WHERE spec_id = %s ORDER BY path, version DESC) d WHERE body IS NOT NULL",
        (spec_id,),
    )
    return (await cur.fetchone())[0]


async def write_version_locked(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec: dict[str, Any],
    path: str,
    *,
    body: str | None,
    base_version: int,
    note: str | None,
    sources: list,
    client_key: str | None,
    event: tuple[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Write the next version of `path` in a spec the caller holds locked (`lock_spec` row).
    A version after `approved` returns the spec to `review`. `event` overrides the event kind
    and adds to its detail (accepting a suggestion is one event, not two)."""
    spec_id = spec["id"]
    if client_key is not None:
        cur = await conn.cursor(row_factory=dict_row).execute(
            f"SELECT {_VERSION_COLUMNS} FROM spec_versions v"
            " WHERE v.spec_id = %s AND v.client_key = %s",
            (spec_id, client_key),
        )
        stored = await cur.fetchone()
        if stored is not None:
            if stored["path"] != path:
                raise InvalidRequest("client_key already used for another document")
            return version_json(stored), False
    current, live = await _current(conn, spec_id, path)
    if base_version != current:
        raise StaleVersion(current)
    if body is None and not live:
        raise NotFound
    if body is not None and not live and await _live_count(conn, spec_id) >= MAX_DOCUMENTS:
        raise TooManyDocuments
    version = await _insert_version(
        conn, actor, spec_id, path, current + 1, body, note, sources, client_key
    )
    returned = underlying(spec["status"], spec["previous_status"]) == "approved"
    status_column = "previous_status" if spec["status"] == "blocked" else "status"
    await conn.execute(
        "UPDATE specs SET updated_at = now()"
        + (f", {status_column} = 'review', version = version + 1" if returned else "")
        + " WHERE id = %s",
        (spec_id,),
    )
    kind, extra = event or ("document_put", {})
    detail: dict[str, Any] = {"path": path, "version": current + 1, **extra}
    if body is None:
        detail["removed"] = True
    if returned:
        detail["status"] = {"from": "approved", "to": "review"}
    await append_spec_event(conn, spec_id, actor, kind, detail)
    await enqueue_hook_event(
        conn, "spec_updated", spec["project"], actor.kind, spec=spec_key(spec_id)
    )
    await _notify_owner(conn, actor, spec)
    await notify_spec_changed(conn, spec_id)
    return version, True


async def put_document(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    path: str,
    *,
    body: str | None,
    base_version: int,
    note: str | None,
    sources: list,
    client_key: str | None,
) -> tuple[dict[str, Any], bool]:
    """Write the next version of one document (body None removes it); returns (version,
    created). A replayed (spec, client_key) returns the stored version. Raises NotFound,
    StaleVersion, InvalidPath, TooLarge, TooManyDocuments, InvalidRequest."""
    check_path(path)
    check_body(body)
    _check_version_input(note, sources)
    async with conn.transaction():
        spec = await lock_spec(conn, actor, spec_id)
        return await write_version_locked(
            conn,
            actor,
            spec,
            path,
            body=body,
            base_version=base_version,
            note=note,
            sources=sources,
            client_key=client_key,
        )


async def get_document(
    conn: psycopg.AsyncConnection, spec_id: int, path: str, version: int | None
) -> dict[str, Any] | None:
    """One version of a document with its body (the current one when `version` is None); None
    when missing or a removal tombstone. The caller has checked the spec is visible."""
    where = "v.spec_id = %s AND v.path = %s"
    params: tuple = (spec_id, path)
    if version is not None:
        where += " AND v.version = %s"
        params = (*params, version)
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT {_VERSION_COLUMNS}, v.body FROM spec_versions v WHERE {where}"
        " ORDER BY v.version DESC LIMIT 1",
        params,
    )
    row = await cur.fetchone()
    if row is None or row["body"] is None:
        return None
    return version_json(row)


async def list_documents(conn: psycopg.AsyncConnection, spec_id: int) -> list[dict[str, Any]]:
    """The current version of every live document (no bodies), by path."""
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT * FROM (SELECT DISTINCT ON (v.path) {_VERSION_COLUMNS}, v.body IS NULL AS gone"
        " FROM spec_versions v WHERE v.spec_id = %s ORDER BY v.path, v.version DESC) d"
        " WHERE NOT gone ORDER BY path",
        (spec_id,),
    )
    out = []
    for row in await cur.fetchall():
        row.pop("gone")
        out.append(version_json(row))
    return out


async def list_versions(
    conn: psycopg.AsyncConnection, spec_id: int, path: str, limit: int, cursor: int | None
) -> tuple[list[dict[str, Any]], int | None]:
    """One document's history, newest first, without bodies; the next cursor is the last
    version listed (pass it back to page further)."""
    where = "v.spec_id = %s AND v.path = %s"
    params: tuple = (spec_id, path)
    if cursor is not None:
        where += " AND v.version < %s"
        params = (*params, cursor)
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT {_VERSION_COLUMNS}, v.body IS NULL AS removed FROM spec_versions v"
        f" WHERE {where} ORDER BY v.version DESC LIMIT %s",
        (*params, limit + 1),
    )
    rows = await cur.fetchall()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = rows[-1]["version"]
    return [version_json(r) for r in rows], next_cursor


async def soft_delete(conn: psycopg.AsyncConnection, actor: Actor, spec_id: int) -> None:
    """Delete a spec for good from every read: sets `deleted_at` (the name is free again) and
    detaches its tasks (each gets a `spec_detached` event; steps lose their number, plan client
    key and dependencies). Raises NotFound."""
    async with conn.transaction():
        await lock_spec(conn, actor, spec_id)
        await conn.execute(
            "DELETE FROM task_deps d USING tasks t WHERE t.id = d.task_id AND t.spec_id = %s",
            (spec_id,),
        )
        cur = await conn.execute(
            "UPDATE tasks SET spec_id = NULL, step = NULL,"
            " client_key = CASE WHEN step IS NULL THEN client_key END,"
            " version = version + 1, updated_at = now() WHERE spec_id = %s RETURNING id",
            (spec_id,),
        )
        detached = [r[0] for r in await cur.fetchall()]
        await conn.execute(
            "UPDATE specs SET deleted_at = now(), updated_at = now() WHERE id = %s", (spec_id,)
        )
        for task_id in detached:
            await append_event(conn, task_id, actor, "spec_detached", {"spec": spec_key(spec_id)})
            await notify_changed(conn, task_id)
        await append_spec_event(conn, spec_id, actor, "spec_deleted", {"deleted": True})
        await notify_spec_changed(conn, spec_id)


class UserOnly(Exception):
    pass


class DecisionsOpen(Exception):
    """An agent tried to approve a spec while decisions that block it are open (any kind, any
    linked task); `decisions` is the `open_spec_decisions` list."""

    def __init__(self, decisions: list[dict[str, Any]]) -> None:
        super().__init__("open decisions on linked tasks")
        self.decisions = decisions


class BadCursor(ValueError):
    pass


PATCH_FIELDS = ("title", "status", "labels", "project", "assignee_session")


async def list_specs(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    *,
    project: str | None = None,
    status: str | None = None,
    labels: list[str] | None = None,
    name: str | None = None,
    blocked: bool | None = None,
    assignee_session: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Live specs of the actor's projects, newest first, without documents; the cursor is the
    last id listed. Scope applies to every page. `blocked` True keeps blocked specs only, False
    the others."""
    scope, params = scoped(actor, "s.project")
    where = ["TRUE" + scope]
    args: list[Any] = [*params]
    for column, value in (
        ("s.project", project),
        ("s.status", status),
        ("s.name", name),
        ("s.assignee_session", assignee_session),
    ):
        if value is not None:
            where.append(f"{column} = %s")
            args.append(value)
    if blocked is not None:
        where.append("s.status = 'blocked'" if blocked else "s.status <> 'blocked'")
    if labels:
        where.append("s.labels && %s::text[]")
        args.append(labels)
    if cursor is not None:
        if not cursor.isdigit():
            raise BadCursor("invalid cursor")
        where.append("s.id < %s")
        args.append(int(cursor))
    rows = await _spec_rows(
        conn, " AND ".join(where) + " ORDER BY s.id DESC LIMIT %s", (*args, limit + 1)
    )
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = str(rows[-1]["id"])
    return [spec_row_json(r) for r in rows], next_cursor


async def open_spec_decisions(conn: psycopg.AsyncConnection, spec_id: int) -> list[dict[str, Any]]:
    """The open decisions that block the spec (S-140 Q12: any kind, on linked tasks of any
    status, plan steps included), as `{task, id, question}` by task id then decision id. The one
    query behind the agent approval check and the gate's `approvable`, so both agree with
    `blocked`."""
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT 'T-' || t.id AS task, d.id, d.question {OPEN_ON_SPEC} ORDER BY t.id, d.id",
        (spec_id,),
    )
    return list(await cur.fetchall())


async def _open_questions(conn: psycopg.AsyncConnection, spec_id: int) -> bool:
    """Any open question on the spec's open or in_progress linked tasks: what S-78 waits for
    before it approves on the last answer (an open approval does not hold it back; it keeps the
    approved spec blocked instead)."""
    cur = await conn.execute(
        "SELECT 1 FROM decisions d JOIN tasks t ON t.id = d.task_id WHERE t.spec_id = %s"
        " AND t.status IN ('open', 'in_progress') AND d.status = 'open' AND d.kind = 'question'"
        " LIMIT 1",
        (spec_id,),
    )
    return await cur.fetchone() is not None


async def record_spec_update(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    after: dict[str, Any],
    detail: dict[str, Any],
    *,
    approved: bool,
) -> None:
    """The tail of every spec write, after its UPDATE: log one `spec_updated` event with `detail`
    and notify. An approval also records the document versions it approved and queues one start
    (`after` is the spec row as written: project, assignee_session, created_by_session). The
    owner approving its own spec starts nothing (S-51 Q2); every other approval queues one start,
    whose nudge replaces the generic spec notice. An approval that leaves the spec blocked queues
    nothing: whatever unblocks it does (`sync_blocked`, S-140 Q8)."""
    if approved:
        detail["versions"] = {d["path"]: d["version"] for d in await list_documents(conn, spec_id)}
    event_id = await append_spec_event(conn, spec_id, actor, "spec_updated", detail)
    await enqueue_hook_event(
        conn, "spec_updated", after["project"], actor.kind, spec=spec_key(spec_id)
    )
    if approved and await _stored_status(conn, spec_id) == "approved":
        owner = await spec_owner(
            conn, spec_id, after["assignee_session"], after["created_by_session"]
        )
        if actor.kind == "user" or actor.session_id != owner:
            from agents_taskboard.db.spec_starts import insert_start

            await insert_start(conn, spec_id, event_id, after["project"])
    await notify_spec_changed(conn, spec_id)


async def _stored_status(conn: psycopg.AsyncConnection, spec_id: int) -> str:
    cur = await conn.execute("SELECT status FROM specs WHERE id = %s", (spec_id,))
    return (await cur.fetchone())[0]


async def approve_on_last_answer(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec: dict[str, Any],
    task_id: int,
    decision_id: int,
) -> bool:
    """Approve the locked spec `spec` (a `lock_spec` row) after the user answered a question on
    `task_id`. Only for a draft or review spec that was never approved before and has documents,
    when the task is still linked to it and is not a step, and no question on its open or
    in_progress linked tasks is open. Event detail carries `by: decisions_answered`; the event
    keeps `status.to == approved`."""
    spec_id = spec["id"]
    status = underlying(spec["status"], spec["previous_status"])
    if status not in ("draft", "review") or await _open_questions(conn, spec_id):
        return False
    cur = await conn.execute(
        "SELECT 1 FROM tasks WHERE id = %s AND spec_id = %s AND step IS NULL", (task_id, spec_id)
    )
    if await cur.fetchone() is None or not await list_documents(conn, spec_id):
        return False
    cur = await conn.execute(
        "SELECT 1 FROM events WHERE spec_id = %s AND kind = 'spec_updated'"
        " AND detail->'status'->>'to' = 'approved' LIMIT 1",
        (spec_id,),
    )
    if await cur.fetchone() is not None:
        return False
    status_column = "previous_status" if spec["status"] == "blocked" else "status"
    await conn.execute(
        f"UPDATE specs SET {status_column} = 'approved', version = version + 1,"
        " updated_at = now() WHERE id = %s",
        (spec_id,),
    )
    detail: dict[str, Any] = {
        "fields": ["status"],
        "status": {"from": status, "to": "approved"},
        "by": "decisions_answered",
        "decision_id": decision_id,
    }
    await sync_blocked(conn, actor, spec_id, queue_start=False)
    await record_spec_update(conn, actor, spec_id, spec, detail, approved=True)
    return True


def _columns(changed: dict[str, Any], was_blocked: bool) -> dict[str, Any]:
    """The columns a PATCH writes: on a blocked spec a new status goes to `previous_status`
    (the block stays until `sync_blocked`), and archiving clears the block."""
    columns = dict(changed)
    if was_blocked and "status" in columns:
        if columns["status"] == "archived":
            columns["previous_status"] = None
        else:
            columns["previous_status"] = columns.pop("status")
    return columns


async def _moved(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, old: str, new: str
) -> None:
    """The spec moved project: its starts follow and each task (moved by the FK cascade) gets a
    `project_changed` event."""
    from agents_taskboard.db.spec_starts import move_spec_starts

    await move_spec_starts(conn, spec_id, old, new)
    cur = await conn.execute(
        "UPDATE tasks SET version = version + 1, updated_at = now()"
        " WHERE spec_id = %s RETURNING id",
        (spec_id,),
    )
    for (task_id,) in sorted(await cur.fetchall()):
        await append_event(
            conn,
            task_id,
            actor,
            "project_changed",
            {"from": old, "to": new, "spec": spec_key(spec_id)},
        )
        await notify_changed(conn, task_id)


async def patch_spec(  # noqa: C901, PLR0912
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    version: int,
    changes: dict[str, Any],
) -> bool:
    """Apply `changes` (keys of PATCH_FIELDS, plus `assignee_slug` with `assignee_session`) if
    `version` is current; returns whether anything changed. An agent may assign only itself and
    clear only itself (UserOnly). An agent that is not a superleader approves only when no decision
    on the spec's open or in_progress linked tasks is open (else DecisionsOpen), checked under the
    spec row lock in the same transaction; the user and superleaders approve always. A move takes
    the spec's tasks along (FK cascade); each moved task gets a `project_changed` event. One spec
    event per write; an approval records the document versions it approved. Raises NotFound,
    StaleVersion, UserOnly, DecisionsOpen, NameTaken, InvalidRequest.

    `status` compares with and writes the status under a block (S-140): approving a blocked
    spec sets its remembered status, and it stays blocked while decisions are open; archiving
    always unblocks. Nobody sets `blocked` or `in_progress` directly (S-182), and approving an
    in_progress spec changes nothing."""
    if changes.get("status") == "blocked":
        raise InvalidRequest("blocked follows open decisions and cannot be set")
    if changes.get("status") == "in_progress":
        raise InvalidRequest("in_progress follows the first step claim and cannot be set")
    scope, params = scoped(actor, "s.project")
    async with conn.transaction():
        cur = await conn.cursor(row_factory=dict_row).execute(
            "SELECT s.id, s.version, s.title, s.status, s.previous_status, s.labels, s.project,"
            " s.assignee_session, s.assignee_slug, s.created_by_session FROM specs s"
            f" WHERE s.id = %s AND s.deleted_at IS NULL{scope} FOR UPDATE",
            (spec_id, *params),
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFound
        if row["version"] != version:
            raise StaleVersion(row["version"])
        was_blocked = row["status"] == "blocked"
        row["status"] = underlying(row["status"], row.pop("previous_status"))
        changed = {k: changes[k] for k in PATCH_FIELDS if k in changes and row[k] != changes[k]}
        if row["status"] == "in_progress" and changed.get("status") == "approved":
            del changed["status"]  # already past approval: a second start would queue
        if actor.kind == "agent":
            if changed.get("status") == "approved" and not actor.is_superleader:
                open_ = await open_spec_decisions(conn, spec_id)
                if open_:
                    raise DecisionsOpen(open_)
            if "assignee_session" in changed:
                new = changed["assignee_session"]
                old = row["assignee_session"]
                if new is not None and new != actor.session_id:
                    raise UserOnly("an agent can assign only itself")
                if new is None and old not in (None, actor.session_id):
                    raise UserOnly("an agent can clear only its own assignment")
        if not changed:
            return False
        if "assignee_session" in changed:
            changed["assignee_slug"] = changes.get("assignee_slug")
        columns = _columns(changed, was_blocked)
        assignments = ", ".join(f"{k} = %s" for k in columns)
        try:
            async with conn.transaction():
                await conn.execute(
                    f"UPDATE specs SET {assignments}, version = version + 1, updated_at = now()"
                    " WHERE id = %s",
                    (*columns.values(), spec_id),
                )
        except psycopg.errors.UniqueViolation:
            raise NameTaken from None
        detail: dict[str, Any] = {"fields": [k for k in changed if k != "assignee_slug"]}
        if "status" in changed:
            detail["status"] = {"from": row["status"], "to": changed["status"]}
        if "project" in changed:
            detail["project"] = {"from": row["project"], "to": changed["project"]}
            await _moved(conn, actor, spec_id, row["project"], changed["project"])
        if "status" in changed:
            await sync_blocked(conn, actor, spec_id, queue_start=False)
        await record_spec_update(
            conn,
            actor,
            spec_id,
            {**row, **changed},
            detail,
            approved=changed.get("status") == "approved",
        )
        return True


COMMENT_CAP = 16 * 1024
MAX_ATTACHMENTS = 10


class AlreadyResolved(Exception):
    pass


class AlreadyDecided(Exception):
    pass


class NoSuggestion(Exception):
    pass


_COMMENT_COLUMNS = (
    "c.id, c.path, c.version, c.anchor, c.body, c.suggestion, c.suggestion_status,"
    " c.accepted_version, c.decided_at, c.decided_by_kind, c.decided_by_session,"
    " c.decided_by_slug, c.attachments, c.resolved_at, c.resolved_by_kind,"
    " c.resolved_by_session, c.resolved_by_slug, c.created_by_kind, c.created_by_session,"
    " c.created_by_slug, c.created_at"
)


def comment_json(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    by = {p: _by(p, row) for p in ("decided_by", "resolved_by", "created_by")}
    return {**row, **by}


async def _comment(
    conn: psycopg.AsyncConnection, spec_id: int, comment_id: int, lock: bool = False
) -> dict[str, Any] | None:
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT {_COMMENT_COLUMNS} FROM spec_comments c WHERE c.id = %s AND c.spec_id = %s"
        + (" FOR UPDATE" if lock else ""),
        (comment_id, spec_id),
    )
    return await cur.fetchone()


async def _replayed_comment(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, client_key: str
) -> int | None:
    if actor.session_id is None:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('spec-comment:' || %s || ':' || %s))",
            (spec_id, client_key),
        )
        cur = await conn.execute(
            "SELECT id FROM spec_comments WHERE spec_id = %s AND created_by_session IS NULL"
            " AND client_key = %s",
            (spec_id, client_key),
        )
    else:
        cur = await conn.execute(
            "SELECT id FROM spec_comments WHERE spec_id = %s AND created_by_session = %s"
            " AND client_key = %s",
            (spec_id, actor.session_id, client_key),
        )
    row = await cur.fetchone()
    return row[0] if row else None


async def _require_document(
    conn: psycopg.AsyncConnection, spec_id: int, path: str, version: int | None
) -> None:
    """A comment's path names a live document and its version one that exists; else NotFound."""
    _, live = await _current(conn, spec_id, path)
    if not live:
        raise NotFound
    if version is not None:
        cur = await conn.execute(
            "SELECT 1 FROM spec_versions WHERE spec_id = %s AND path = %s AND version = %s",
            (spec_id, path, version),
        )
        if await cur.fetchone() is None:
            raise NotFound


async def add_plain_comment(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, body: str
) -> tuple[dict[str, Any], bool]:
    """A spec-level comment with no anchor, suggestion or attachments."""
    return await add_comment(
        conn,
        actor,
        spec_id,
        path=None,
        version=None,
        anchor=None,
        body=body,
        suggestion=None,
        attachments=[],
        client_key=None,
    )


async def add_comment(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    spec_id: int,
    *,
    path: str | None,
    version: int | None,
    anchor: str | None,
    body: str,
    suggestion: str | None,
    attachments: list,
    client_key: str | None,
) -> tuple[dict[str, Any], bool]:
    """Comment on a spec (optionally a document version and anchor, with a proposed
    replacement); returns (comment, created). A replayed (spec, creator, client_key) returns the
    stored comment. Raises NotFound, TooLarge, InvalidPath, InvalidRequest."""
    if path is not None:
        check_path(path)
    if suggestion is not None and path is None:
        raise InvalidRequest("a suggestion needs the document path")
    if len(attachments) > MAX_ATTACHMENTS:
        raise InvalidRequest(f"more than {MAX_ATTACHMENTS} attachments")
    check_body(body, COMMENT_CAP)
    check_body(suggestion)
    async with conn.transaction():
        spec = await lock_spec(conn, actor, spec_id)
        if path is not None:
            await _require_document(conn, spec_id, path, version)
        if client_key is not None:
            existing = await _replayed_comment(conn, actor, spec_id, client_key)
            if existing is not None:
                stored = await _comment(conn, spec_id, existing)
                assert stored is not None
                return comment_json(stored), False
        cur = await conn.execute(
            "INSERT INTO spec_comments (spec_id, path, version, anchor, body, suggestion,"
            " suggestion_status, attachments, created_by_kind, created_by_session,"
            " created_by_slug, client_key)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                spec_id,
                path,
                version,
                anchor,
                body,
                suggestion,
                None if suggestion is None else "open",
                Jsonb(attachments),
                actor.kind,
                actor.session_id,
                actor.slug,
                client_key,
            ),
        )
        comment_id = (await cur.fetchone())[0]
        await append_spec_event(conn, spec_id, actor, "comment_added", {"comment_id": comment_id})
        await _notify_owner(conn, actor, spec)
        await notify_spec_changed(conn, spec_id)
        stored = await _comment(conn, spec_id, comment_id)
        assert stored is not None
        return comment_json(stored), True


async def list_comments(
    conn: psycopg.AsyncConnection, spec_id: int, path: str | None, open_only: bool | None
) -> list[dict[str, Any]]:
    """Comments of a visible spec, oldest first; `open_only` True keeps unresolved ones, False
    resolved ones, None all."""
    where = "c.spec_id = %s"
    params: list[Any] = [spec_id]
    if path is not None:
        where += " AND c.path = %s"
        params.append(path)
    if open_only is not None:
        where += " AND c.resolved_at IS NULL" if open_only else " AND c.resolved_at IS NOT NULL"
    cur = await conn.cursor(row_factory=dict_row).execute(
        f"SELECT {_COMMENT_COLUMNS} FROM spec_comments c WHERE {where} ORDER BY c.id", params
    )
    return [comment_json(r) for r in await cur.fetchall()]


async def resolve_comment(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, comment_id: int
) -> dict[str, Any]:
    """Resolve an open comment (status-guarded). Raises NotFound, AlreadyResolved."""
    async with conn.transaction():
        await lock_spec(conn, actor, spec_id)
        cur = await conn.execute(
            "UPDATE spec_comments SET resolved_at = now(), resolved_by_kind = %s,"
            " resolved_by_session = %s, resolved_by_slug = %s"
            " WHERE id = %s AND spec_id = %s AND resolved_at IS NULL RETURNING id",
            (actor.kind, actor.session_id, actor.slug, comment_id, spec_id),
        )
        if await cur.fetchone() is None:
            if await _comment(conn, spec_id, comment_id) is None:
                raise NotFound
            raise AlreadyResolved
        await append_spec_event(
            conn, spec_id, actor, "comment_resolved", {"comment_id": comment_id}
        )
        await notify_spec_changed(conn, spec_id)
        stored = await _comment(conn, spec_id, comment_id)
        assert stored is not None
        return comment_json(stored)


async def _open_suggestion(
    conn: psycopg.AsyncConnection, spec_id: int, comment_id: int
) -> dict[str, Any]:
    stored = await _comment(conn, spec_id, comment_id, lock=True)
    if stored is None:
        raise NotFound
    if stored["suggestion_status"] is None:
        raise NoSuggestion
    if stored["suggestion_status"] != "open":
        raise AlreadyDecided
    return stored


async def _decide(
    conn: psycopg.AsyncConnection,
    actor: Actor,
    comment_id: int,
    status: str,
    accepted_version: int | None,
) -> None:
    cur = await conn.execute(
        "UPDATE spec_comments SET suggestion_status = %s, accepted_version = %s,"
        " decided_at = now(), decided_by_kind = %s, decided_by_session = %s,"
        " decided_by_slug = %s, resolved_at = coalesce(resolved_at, now()),"
        " resolved_by_kind = CASE WHEN resolved_at IS NULL THEN %s ELSE resolved_by_kind END,"
        " resolved_by_session = CASE WHEN resolved_at IS NULL THEN %s"
        "   ELSE resolved_by_session END,"
        " resolved_by_slug = CASE WHEN resolved_at IS NULL THEN %s ELSE resolved_by_slug END"
        " WHERE id = %s AND suggestion_status = 'open' RETURNING id",
        (
            status,
            accepted_version,
            actor.kind,
            actor.session_id,
            actor.slug,
            actor.kind,
            actor.session_id,
            actor.slug,
            comment_id,
        ),
    )
    if await cur.fetchone() is None:
        raise AlreadyDecided


async def accept_suggestion(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, comment_id: int, version: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Write the comment's whole suggestion as the next version of its document, based on
    `version`, and mark the suggestion accepted and the comment resolved; one transaction, one
    event. Returns (version, comment). Raises NotFound, NoSuggestion, AlreadyDecided,
    StaleVersion (nothing changes)."""
    async with conn.transaction():
        spec = await lock_spec(conn, actor, spec_id)
        stored = await _open_suggestion(conn, spec_id, comment_id)
        written, _ = await write_version_locked(
            conn,
            actor,
            spec,
            stored["path"],
            body=stored["suggestion"],
            base_version=version,
            note=f"Accepted proposed edit from comment {comment_id}",
            sources=stored["attachments"][:MAX_SOURCES],
            client_key=None,
            event=("suggestion_accepted", {"comment_id": comment_id}),
        )
        await _decide(conn, actor, comment_id, "accepted", written["version"])
        decided = await _comment(conn, spec_id, comment_id)
        assert decided is not None
        return written, comment_json(decided)


async def dismiss_suggestion(
    conn: psycopg.AsyncConnection, actor: Actor, spec_id: int, comment_id: int
) -> dict[str, Any]:
    """Mark the suggestion dismissed and the comment resolved. Raises NotFound, NoSuggestion,
    AlreadyDecided."""
    async with conn.transaction():
        spec = await lock_spec(conn, actor, spec_id)
        await _open_suggestion(conn, spec_id, comment_id)
        await _decide(conn, actor, comment_id, "dismissed", None)
        await append_spec_event(
            conn, spec_id, actor, "suggestion_dismissed", {"comment_id": comment_id}
        )
        await _notify_owner(conn, actor, spec)
        await notify_spec_changed(conn, spec_id)
        decided = await _comment(conn, spec_id, comment_id)
        assert decided is not None
        return comment_json(decided)
