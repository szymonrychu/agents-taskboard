"""handle_new: nudge a live spec owner or queue the start (S-51 Q3, Q10)."""

import uuid

import httpx
import pytest
from agents_common.fake_orchestrator import FakeOrchestrator
from agents_common.orchestrator import OrchestratorClient

from agents_taskboard.api.actors import Actor
from agents_taskboard.autostart import handle_new
from agents_taskboard.db import spec_starts as repo
from agents_taskboard.db.events import append_spec_event
from agents_taskboard.db.specs import spec_key

USER = Actor(kind="user")


@pytest.fixture
def fake() -> FakeOrchestrator:
    return FakeOrchestrator()


@pytest.fixture
async def client(fake: FakeOrchestrator):
    c = OrchestratorClient(
        "http://orch.test", fake.token, transport=httpx.ASGITransport(app=fake.app)
    )
    yield c
    await c.aclose()


def add_session(fake: FakeOrchestrator, desired: str = "active") -> str:
    sid = str(uuid.uuid4())
    fake.sessions[sid] = {"id": sid, "slug": "s", "desired": desired}
    return sid


async def new_start(
    pool,
    name: str,
    owner: str | None,
    project: str = "default",
    trigger: str = "approval",
    asker: str | None = None,
) -> tuple[int, int]:
    """One spec (assigned to `owner`) with a `new` start; returns (spec id, start id)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO specs (name, title, project, created_by_kind, assignee_session, status)"
            " VALUES (%s, 't', %s, 'user', %s, 'approved') RETURNING id",
            (name, project, owner),
        )
        spec_id = (await cur.fetchone())[0]
        event_id = await append_spec_event(conn, spec_id, USER, "spec_updated", {})
        start_id = await repo.insert_start(
            conn, spec_id, event_id, project, trigger=trigger, owner_session=asker
        )
    return spec_id, start_id


async def run(pool, client) -> bool | None:
    return await handle_new(pool, client, 0.05, 0.1)


def row(conn, start_id):
    return conn.execute(
        "SELECT status, mode, position, attempts, next_attempt_at > now()"
        " FROM spec_starts WHERE id = %s",
        (start_id,),
    ).fetchone()


def events(conn, spec_id, kind):
    return [
        r[0]
        for r in conn.execute(
            "SELECT detail FROM events WHERE spec_id = %s AND kind = %s ORDER BY id",
            (spec_id, kind),
        ).fetchall()
    ]


async def test_live_owner_is_nudged_once(pool, conn, fake, client):
    owner = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", owner)
    assert await run(pool, client) is True
    assert not fake.messages
    assert fake.sessions[owner]["spec_key"] == spec_key(spec_id)
    assert fake.sessions[owner]["spec_trigger"] == "approved"
    assert row(conn, start_id)[:2] == ("handled", "nudged")
    assert await run(pool, client) is None
    (detail,) = events(conn, spec_id, "implementation_triggered")
    assert detail == {"start_id": start_id, "mode": "nudged", "session_id": owner}


async def test_nudge_not_gated_by_unconfigured_project(pool, conn, fake, client):
    owner = add_session(fake)
    _, start_id = await new_start(pool, "a", owner, project="nowhere")
    assert conn.execute("SELECT count(*) FROM project_settings").fetchone() == (0,)
    assert await run(pool, client) is True
    assert row(conn, start_id)[:2] == ("handled", "nudged")


async def test_gone_owner_enqueues(pool, conn, fake, client):
    spec_id, start_id = await new_start(pool, "a", str(uuid.uuid4()))
    assert await run(pool, client) is True
    assert row(conn, start_id)[:3] == ("queued", None, 1)
    assert not fake.messages
    (detail,) = events(conn, spec_id, "implementation_queued")
    assert detail == {"start_id": start_id, "project": "default", "position": 1}


async def test_deleting_owner_enqueues(pool, conn, fake, client):
    owner = add_session(fake, desired="deleting")
    _, start_id = await new_start(pool, "a", owner)
    assert await run(pool, client) is True
    assert row(conn, start_id)[0] == "queued"
    assert not fake.messages


async def test_no_owner_enqueues(pool, conn, fake, client):
    spec_id, start_id = await new_start(pool, "a", None)
    assert await run(pool, client) is True
    assert row(conn, start_id)[:3] == ("queued", None, 1)
    assert len(events(conn, spec_id, "implementation_queued")) == 1


async def test_orchestrator_down_retries_later(pool, conn, fake, client):
    owner = add_session(fake)
    _, start_id = await new_start(pool, "a", owner)
    fake.fail_next("get_session", 503)
    assert await run(pool, client) is False
    status, _, _, attempts, future = row(conn, start_id)
    assert (status, attempts, future) == ("new", 1, True)
    assert not fake.messages


async def test_unconfigured_project_still_queues(pool, conn, fake, client):
    _, a = await new_start(pool, "a", None, project="nowhere")
    _, b = await new_start(pool, "b", None, project="nowhere")
    assert await run(pool, client) is True
    assert await run(pool, client) is True
    assert row(conn, a)[:3] == ("queued", None, 1)
    assert row(conn, b)[:3] == ("queued", None, 2)
    assert conn.execute(
        "SELECT count(*) FROM spec_starts WHERE status='in_progress'"
    ).fetchone() == (0,)


async def test_deleted_spec_fails_the_start(pool, conn, fake, client):
    spec_id, start_id = await new_start(pool, "a", None)
    conn.execute("UPDATE specs SET deleted_at = now() WHERE id = %s", (spec_id,))
    assert await run(pool, client) is True
    status = conn.execute(
        "SELECT status, error FROM spec_starts WHERE id = %s", (start_id,)
    ).fetchone()
    assert status == ("failed", "spec_deleted")


async def test_failed_attach_retries_later(pool, conn, fake, client):
    owner = add_session(fake)
    _, start_id = await new_start(pool, "a", owner)
    fake.fail_next("attach_spec", 503)
    assert await run(pool, client) is False
    status, _, _, attempts, future = row(conn, start_id)
    assert (status, attempts, future) == ("new", 1, True)
    assert not fake.messages


async def test_no_trigger_event_when_nudge_not_recorded(pool, conn, fake, client, monkeypatch):
    owner = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", owner)

    async def unchanged(*_args, **_kwargs):
        return False

    monkeypatch.setattr(repo, "mark_nudged", unchanged)
    assert await run(pool, client) is True
    assert not events(conn, spec_id, "implementation_triggered")


@pytest.mark.parametrize(
    ("spec_status", "reason"),
    [("review", "spec_not_approved"), ("in_progress", "spec_in_progress")],
)
async def test_invalid_spec_new_approval_row_is_removed(
    pool, conn, fake, client, spec_status, reason
):
    owner = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", owner)
    conn.execute("UPDATE specs SET status = %s WHERE id = %s", (spec_status, spec_id))
    assert await run(pool, client) is True
    status = conn.execute(
        "SELECT status, error, position FROM spec_starts WHERE id = %s", (start_id,)
    ).fetchone()
    assert status == ("removed", reason, None)
    assert not fake.messages
    assert events(conn, spec_id, "implementation_trigger_removed") == [
        {"start_id": start_id, "reason": reason}
    ]


@pytest.mark.parametrize("spec_status", ["approved", "in_progress"])
async def test_answer_start_nudges_live_asker_to_continue(pool, conn, fake, client, spec_status):
    asker = add_session(fake)
    spec_id, start_id = await new_start(
        pool, "a", str(uuid.uuid4()), trigger="unblock", asker=asker
    )
    conn.execute("UPDATE specs SET status = %s WHERE id = %s", (spec_status, spec_id))
    assert await run(pool, client) is True
    assert fake.sessions[asker]["spec_key"] == spec_key(spec_id)
    assert fake.sessions[asker]["spec_trigger"] == "unblocked"
    assert row(conn, start_id)[:2] == ("handled", "nudged")


async def test_answer_start_with_nobody_live_enqueues(pool, conn, fake, client):
    _, start_id = await new_start(pool, "a", None, trigger="unblock", asker=str(uuid.uuid4()))
    assert await run(pool, client) is True
    assert row(conn, start_id)[:3] == ("queued", None, 1)
    assert not fake.messages


async def test_live_gate_task_assignee_is_nudged(pool, conn, fake, client):
    worker = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", None)
    conn.execute(
        "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, assignee_session)"
        " VALUES ('gate', 'task', 'open', 'user', %s, %s)",
        (spec_id, worker),
    )
    conn.execute(
        "UPDATE specs SET created_by_session = %s WHERE id = %s", (str(uuid.uuid4()), spec_id)
    )
    assert await run(pool, client) is True
    assert fake.sessions[worker]["spec_key"] == spec_key(spec_id)
    assert row(conn, start_id)[:2] == ("handled", "nudged")


async def test_live_impl_session_by_slug_is_nudged(pool, conn, fake, client):
    spec_id, start_id = await new_start(pool, "a", None)
    impl = add_session(fake)
    fake.sessions[impl]["slug"] = f"spec-s-{spec_id}-impl-1"
    other = add_session(fake)
    fake.sessions[other]["slug"] = f"spec-s-{spec_id}0-impl-1"
    assert await run(pool, client) is True
    assert fake.sessions[impl]["spec_key"] == spec_key(spec_id)
    assert row(conn, start_id)[:2] == ("handled", "nudged")


async def test_last_started_session_is_a_candidate(pool, conn, fake, client):
    spec_id, first = await new_start(pool, "a", None)
    started = add_session(fake)
    conn.execute(
        "UPDATE spec_starts SET status = 'handled', mode = 'started', session_id = %s"
        " WHERE id = %s",
        (started, first),
    )
    async with pool.connection() as aconn:
        event_id = await append_spec_event(aconn, spec_id, USER, "spec_unblocked", {})
        second = await repo.insert_start(aconn, spec_id, event_id, "default", trigger="unblock")
    assert await run(pool, client) is True
    assert fake.sessions[started]["spec_key"] == spec_key(spec_id)
    assert row(conn, second)[:2] == ("handled", "nudged")


async def test_rejected_attach_fails_the_start(pool, conn, fake, client):
    owner = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", owner)
    fake.fail_next("attach_spec", 422)
    assert await run(pool, client) is True
    assert row(conn, start_id)[0] == "failed"
    (detail,) = events(conn, spec_id, "implementation_trigger_failed")
    assert detail["start_id"] == start_id


async def test_live_step_task_assignee_is_nudged_and_skip_recorded(pool, conn, fake, client):
    worker = add_session(fake)
    spec_id, start_id = await new_start(pool, "a", None)
    conn.execute(
        "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, step, assignee_session)"
        " VALUES ('work', 'task', 'in_progress', 'user', %s, 1, %s)",
        (spec_id, worker),
    )
    assert await run(pool, client) is True
    assert fake.sessions[worker]["spec_key"] == spec_key(spec_id)
    assert row(conn, start_id)[:2] == ("handled", "nudged")
    assert events(conn, spec_id, "implementation_skipped") == [
        {"reason": "live_owner", "session": worker}
    ]
