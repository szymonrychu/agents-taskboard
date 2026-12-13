"""run_queues: start queued specs under the project limit and usage gate (S-51 Q9, Q11-Q14)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from agents_common.fake_orchestrator import FakeOrchestrator
from agents_common.orchestrator import OrchestratorClient

from agents_taskboard.api.actors import Actor
from agents_taskboard.autostart import (
    _clear_task_assignee,
    resume_in_progress,
    run_queues,
    start_slug,
)
from agents_taskboard.db import spec_starts as repo
from agents_taskboard.db.events import append_spec_event
from agents_taskboard.db.project_settings import patch_settings
from agents_taskboard.db.specs import clear_assignee, spec_key
from agents_taskboard.db.steps import in_progress_specs, release_in_progress
from agents_taskboard.notifier import run_notifier
from agents_taskboard.usage import UsageReading

USER = Actor(kind="user")
LOW = UsageReading(five_hour=10.0, seven_day=10.0)


class StubUsage:
    def __init__(self, reading: UsageReading | None) -> None:
        self.reading = reading

    async def current(self) -> UsageReading | None:
        return self.reading


@pytest.fixture
def fake() -> FakeOrchestrator:
    f = FakeOrchestrator()
    f.add_project("a", "A")
    f.add_project("b", "B")
    return f


@pytest.fixture
async def client(fake: FakeOrchestrator):
    c = OrchestratorClient(
        "http://orch.test", fake.token, transport=httpx.ASGITransport(app=fake.app)
    )
    yield c
    await c.aclose()


@pytest.fixture
def preset(fake: FakeOrchestrator) -> str:
    return str(fake.add_preset("impl", project="a").id)


def add_session(fake: FakeOrchestrator, project: str, desired: str = "active") -> str:
    sid = str(uuid.uuid4())
    fake.sessions[sid] = {"id": sid, "slug": f"s-{sid}", "desired": desired, "project": project}
    return sid


async def queued(
    pool,
    name: str,
    preset_id: str | None,
    project: str = "a",
    gate: bool = False,
    trigger: str = "approval",
    enqueue: bool = True,
) -> tuple[int, int, int | None]:
    """One spec with a queued start (`new` with enqueue=False); returns (spec, start, gate task)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO specs (name, title, project, created_by_kind, preset_id, status)"
            " VALUES (%s, 't', %s, 'user', %s, 'approved') RETURNING id",
            (name, project, preset_id),
        )
        spec_id = (await cur.fetchone())[0]
        task_id = None
        if gate:
            cur = await conn.execute(
                "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, project)"
                " VALUES ('gate', 'task', 'open', 'user', %s, %s) RETURNING id",
                (spec_id, project),
            )
            task_id = (await cur.fetchone())[0]
        event_id = await append_spec_event(conn, spec_id, USER, "spec_updated", {})
        start_id = await repo.insert_start(conn, spec_id, event_id, project, trigger=trigger)
        if enqueue:
            await repo.enqueue(conn, start_id, None)
    return spec_id, start_id, task_id


async def configure(pool, project: str, limit: int | None, pct: int | None) -> None:
    async with pool.connection() as conn:
        await patch_settings(
            conn,
            project,
            {"enabled": True, "max_active_sessions": limit, "max_usage_pct": pct},
        )


async def run(pool, client, usage=LOW) -> bool:
    stub = None if usage is None else StubUsage(usage)
    return await run_queues(pool, client, stub, 0.0, 0.0)


def row(conn, start_id):
    return conn.execute(
        "SELECT status, mode, position, hold_reason, error FROM spec_starts WHERE id = %s",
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


def created(fake: FakeOrchestrator, project: str = "a") -> list[dict]:
    return [
        s
        for s in fake.sessions.values()
        if s["slug"].startswith("spec-s-") and s["project"] == project
    ]


def test_start_slug_is_deterministic():
    assert start_slug(12, 3) == "spec-s-12-impl-3"


async def test_unconfigured_project_holds_autostart_off(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await run(pool, client)
    assert row(conn, a)[:4] == ("queued", None, 1, "autostart_off")
    await configure(pool, "a", 2, None)
    await run(pool, client)
    assert row(conn, a)[3] == "autostart_off"
    assert not created(fake)


async def test_setting_both_values_releases_queue(pool, conn, fake, client, preset):
    spec_id, a, gate_id = await queued(pool, "a", preset, gate=True)
    await run(pool, client)
    await configure(pool, "a", 2, 90)
    assert await run(pool, client) is True
    (session,) = created(fake)
    assert session["slug"] == f"spec-s-{spec_id}-impl-1"
    assert session["spec_key"] == spec_key(spec_id)
    assert session["spec_trigger"] == "approved"
    assert not fake.messages
    assert row(conn, a)[:4] == ("handled", "started", None, None)
    (detail,) = events(conn, spec_id, "implementation_triggered")
    assert detail == {
        "start_id": a,
        "mode": "started",
        "slug": session["slug"],
        "session_id": session["id"],
    }


async def test_at_limit_holds_head(pool, conn, fake, client, preset):
    add_session(fake, "a")
    add_session(fake, "a")
    add_session(fake, "a", desired="deleting")
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 90)
    assert await run(pool, client) is False
    assert row(conn, a)[:4] == ("queued", None, 1, "at_limit")
    assert not created(fake)


async def test_superleader_session_does_not_count_toward_limit(pool, conn, fake, client, preset):
    sid = add_session(fake, "a")
    fake.sessions[sid]["spec"] = {"session_messaging": True}
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 1, 90)
    assert await run(pool, client) is True
    assert row(conn, a)[:2] == ("handled", "started")


async def test_other_project_sessions_do_not_count(pool, conn, fake, client, preset):
    for _ in range(5):
        add_session(fake, "b")
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 1, 90)
    assert await run(pool, client) is True
    assert row(conn, a)[:2] == ("handled", "started")


async def test_five_hour_at_pct_holds(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 80)
    await run(pool, client, UsageReading(five_hour=80.0, seven_day=10.0))
    assert row(conn, a)[3] == "usage_high"
    assert not created(fake)


async def test_weekly_at_pct_holds(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 80)
    await run(pool, client, UsageReading(five_hour=10.0, seven_day=85.0))
    assert row(conn, a)[3] == "usage_high"
    assert not created(fake)


async def test_absent_five_hour_gates_on_weekly_only(pool, conn, fake, client, preset):
    # Ultra plan: Anthropic turned off the 5h window, so an absent five_hour is no limit.
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 80)
    await run(pool, client, UsageReading(five_hour=None, seven_day=85.0))
    assert row(conn, a)[3] == "usage_high"
    assert not created(fake)
    await run(pool, client, UsageReading(five_hour=None, seven_day=34.0))
    assert row(conn, a)[:2] == ("handled", "started")


async def test_both_below_starts(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 80)
    await run(pool, client, UsageReading(five_hour=79.0, seven_day=79.9))
    assert row(conn, a)[:2] == ("handled", "started")


async def test_usage_missing_holds_usage_unknown(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 80)
    assert await run(pool, client, None) is False
    assert row(conn, a)[3] == "usage_unknown"
    await run(pool, client, UsageReading(five_hour=10.0, seven_day=None))
    assert row(conn, a)[3] == "usage_unknown"
    assert not created(fake)
    assert await run(pool, client) is True
    assert row(conn, a)[:2] == ("handled", "started")


async def test_fifo_by_position_and_one_start_per_pass(pool, conn, fake, client, preset):
    rows = [(await queued(pool, n, preset))[1] for n in ("a", "b", "c")]
    await configure(pool, "a", 3, 90)
    await run(pool, client)
    assert [row(conn, r)[0] for r in rows] == ["handled", "queued", "queued"]
    await run(pool, client)
    assert [row(conn, r)[0] for r in rows] == ["handled", "handled", "queued"]
    assert len(created(fake)) == 2


async def test_moved_row_starts_first(pool, conn, fake, client, preset):
    rows = [(await queued(pool, n, preset))[1] for n in ("a", "b", "c")]
    async with pool.connection() as c:
        await repo.move(c, rows[2], position=1, before=None)
    await configure(pool, "a", 3, 90)
    await run(pool, client)
    assert [row(conn, r)[0] for r in rows] == ["queued", "queued", "handled"]
    first, second = (row(conn, r)[2] for r in rows[:2])
    assert first < second


async def test_slot_frees_then_next_starts(pool, conn, fake, client, preset):
    first = (await queued(pool, "a", preset))[1]
    second = (await queued(pool, "b", preset))[1]
    await configure(pool, "a", 1, 90)
    await run(pool, client)
    await run(pool, client)
    assert row(conn, first)[0] == "handled"
    assert row(conn, second)[0::3] == ("queued", "at_limit")
    (session,) = created(fake)
    fake.discard_session(session["id"])
    assert await run(pool, client) is True
    assert row(conn, second)[:2] == ("handled", "started")


async def test_no_preset_holds_with_one_comment_then_starts_after_project_preset(
    pool, conn, fake, client, gate_preset=None
):
    spec_id, a, gate_id = await queued(pool, "a", None, gate=True)
    fake.add_preset("elsewhere", is_default=True, project="b")
    await configure(pool, "a", 2, 90)
    await run(pool, client)
    await run(pool, client)
    assert row(conn, a) == ("queued", None, 1, "no_preset", None)
    assert not created(fake)
    assert conn.execute(
        "SELECT count(*) FROM comments WHERE task_id = %s", (gate_id,)
    ).fetchone() == (1,)
    default = str(fake.add_preset("dflt", project="a").id)
    async with pool.connection() as c:
        await patch_settings(c, "a", {"preset_id": default})
    assert await run(pool, client) is True
    assert row(conn, a)[:4] == ("handled", "started", None, None)
    (session,) = created(fake)
    assert session["preset_id"] == default
    assert conn.execute(
        "SELECT count(*) FROM comments WHERE task_id = %s", (gate_id,)
    ).fetchone() == (1,)


async def test_no_preset_without_gate_task_comments_on_the_spec(pool, conn, fake, client):
    spec_id, a, _ = await queued(pool, "a", None)
    await configure(pool, "a", 2, 90)
    await run(pool, client)
    await run(pool, client)
    assert row(conn, a)[3] == "no_preset"
    assert conn.execute(
        "SELECT count(*) FROM spec_comments WHERE spec_id = %s", (spec_id,)
    ).fetchone() == (1,)


async def test_spec_preset_used_before_project_preset(pool, conn, fake, client, preset):
    other = str(fake.add_preset("dflt", project="a").id)
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 90)
    async with pool.connection() as c:
        await patch_settings(c, "a", {"preset_id": other})
    await run(pool, client)
    (session,) = created(fake)
    assert session["preset_id"] == preset


async def test_gone_preset_holds_as_preset_not_found_with_one_comment(pool, conn, fake, client):
    spec_id, a, gate_id = await queued(pool, "a", str(uuid.uuid4()), gate=True)
    await configure(pool, "a", 2, 90)
    await run(pool, client)
    await run(pool, client)
    assert row(conn, a) == ("queued", None, 1, "preset_not_found", None)
    assert conn.execute(
        "SELECT count(*) FROM comments WHERE task_id = %s", (gate_id,)
    ).fetchone() == (1,)
    good = str(fake.add_preset("p", project="a").id)
    conn.execute("UPDATE specs SET preset_id = %s WHERE id = %s", (good, spec_id))
    await run(pool, client)
    assert row(conn, a)[:4] == ("handled", "started", None, None)


async def test_unknown_preset_is_not_retried_within_the_backoff(pool, conn, fake, client):
    _, a, _ = await queued(pool, "a", str(uuid.uuid4()))
    await configure(pool, "a", 2, 90)
    stub = StubUsage(LOW)
    calls = []
    real = client.create_session

    async def counting(*args, **kwargs):
        calls.append(1)
        return await real(*args, **kwargs)

    client.create_session = counting
    assert await run_queues(pool, client, stub, 60.0, 600.0) is True
    assert await run_queues(pool, client, stub, 60.0, 600.0) is False
    assert len(calls) == 1
    assert row(conn, a)[:2] == ("queued", None)


@pytest.mark.parametrize("status", [400, 403, 422])
async def test_permanent_4xx_on_create_fails_the_start(pool, conn, fake, client, preset, status):
    spec_id, a, _ = await queued(pool, "a", preset)
    _, b, _ = await queued(pool, "a2", preset)
    await configure(pool, "a", 2, 90)
    fake.fail_next("create_session", status)
    assert await run(pool, client) is True
    assert row(conn, a)[0] == "failed"
    assert row(conn, a)[4] is not None
    assert row(conn, a)[4] != "orchestrator_unavailable"
    (detail,) = events(conn, spec_id, "implementation_trigger_failed")
    assert detail["start_id"] == a
    await run(pool, client)
    assert row(conn, b)[0] != "queued"


async def test_usage_refusal_requeues_at_head(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    _, b, _ = await queued(pool, "b", preset)
    await configure(pool, "a", 2, 90)
    resets = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    fake.refuse_usage(resets)
    await run(pool, client)
    assert row(conn, a)[:4] == ("queued", None, 1, "usage_refused")
    assert row(conn, b)[:3] == ("queued", None, 2)
    (due,) = conn.execute("SELECT next_attempt_at FROM spec_starts WHERE id = %s", (a,)).fetchone()
    assert due == resets + timedelta(seconds=60)
    assert conn.execute("SELECT count(*) FROM spec_starts WHERE status = 'failed'").fetchone() == (
        0,
    )
    # the head waits for the reset and nothing behind it jumps the queue
    await run(pool, client)
    assert row(conn, a)[0] == "queued"
    assert row(conn, b)[0] == "queued"
    assert not created(fake)


async def test_in_progress_leftover_resumes_and_adopts(pool, conn, fake, client, preset):
    spec_id, a, _ = await queued(pool, "a", preset)
    slug = start_slug(spec_id, 1)
    async with pool.connection() as c:
        assert await repo.begin_start(c, a, slug, preset)
    # the crash came after create_session but before the session id was stored
    await client.create_session(preset, slug, project="a")
    assert await run(pool, client) is True
    assert len(created(fake)) == 1
    assert row(conn, a)[:2] == ("handled", "started")
    assert len(events(conn, spec_id, "implementation_triggered")) == 1


@pytest.mark.parametrize(
    ("status", "state", "error"),
    [
        (422, "failed", "internal"),
        (403, "queued", None),
        (500, "queued", None),
    ],
)
async def test_recheck_orchestrator_error_is_contained(
    pool, conn, fake, client, preset, status, state, error
):
    """The live-owner recheck of an in_progress start with no session raising an orchestrator
    error neither escapes the pass nor creates a session: a 422 fails the start, anything
    else requeues it at the head."""
    spec_id, a, _ = await queued(pool, "a", preset)
    async with pool.connection() as c:
        assert await repo.begin_start(c, a, start_slug(spec_id, 1), preset)
    fake.fail_next("list_sessions", status)
    assert await resume_in_progress(pool, client, 0.0, 0.0) is True
    assert row(conn, a)[0] == state
    assert row(conn, a)[4] == error
    assert not created(fake)


async def test_queued_rows_never_expire(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    conn.execute(
        "UPDATE spec_starts SET created_at = now() - interval '30 days',"
        " updated_at = now() - interval '30 days' WHERE id = %s",
        (a,),
    )
    await configure(pool, "a", 2, 90)
    await run(pool, client)
    assert row(conn, a)[:2] == ("handled", "started")


async def test_orchestrator_list_down_holds(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    _, b, _ = await queued(pool, "b", preset, project="b")
    await configure(pool, "a", 2, 90)
    fake.fail_next("list_sessions", 503)
    assert await run(pool, client) is False
    assert row(conn, a)[:4] == ("queued", None, 1, "orchestrator_unavailable")
    assert row(conn, b)[:4] == ("queued", None, 1, "orchestrator_unavailable")
    assert not created(fake)


async def test_orchestrator_down_on_create_requeues(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 90)
    fake.fail_next("create_session", 503)
    await run(pool, client)
    assert row(conn, a)[:4] == ("queued", None, 1, "orchestrator_unavailable")
    assert conn.execute("SELECT attempts FROM spec_starts WHERE id = %s", (a,)).fetchone() == (1,)
    await run(pool, client)
    assert row(conn, a)[:2] == ("handled", "started")


async def test_clear_head_drops_old_hold(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    _, b, _ = await queued(pool, "b", preset)
    await configure(pool, "a", 1, 90)
    await run(pool, client)
    await run(pool, client)
    assert row(conn, b)[3] == "at_limit"
    await configure(pool, "a", 3, 90)
    await run(pool, client)
    assert row(conn, b)[:4] == ("handled", "started", None, None)


async def test_remove_during_pass_wins(pool, conn, fake, client, monkeypatch):
    spec_id, a, _ = await queued(pool, "a", str(fake.add_preset("p", project="a").id))
    await configure(pool, "a", 2, 90)
    real_lock = repo.lock_queue
    fired = []

    async def remove_then_lock(conn, project):
        if not fired:
            fired.append(project)
            async with pool.connection() as c:
                await repo.remove(c, a)
        await real_lock(conn, project)

    monkeypatch.setattr(repo, "lock_queue", remove_then_lock)
    assert await run(pool, client) is False
    assert row(conn, a)[0] == "removed"
    assert not created(fake)


async def test_move_during_pass_starts_nothing_then_new_head(pool, conn, fake, client, monkeypatch):
    default = str(fake.add_preset("dflt", project="a").id)
    _, a, _ = await queued(pool, "a", default)
    _, b, _ = await queued(pool, "b", default)
    await configure(pool, "a", 2, 90)
    real_lock = repo.lock_queue
    fired = []

    async def move_then_lock(conn, project):
        if not fired:
            fired.append(project)
            async with pool.connection() as c:
                await repo.move(c, b, position=1, before=None)
        await real_lock(conn, project)

    monkeypatch.setattr(repo, "lock_queue", move_then_lock)
    await run(pool, client)
    assert row(conn, a)[0] == "queued"
    assert row(conn, b)[0] == "queued"
    assert not created(fake)
    await run(pool, client)
    assert row(conn, b)[0] == "handled"
    assert row(conn, a)[0] == "queued"


async def test_notifier_loop_starts_a_queued_spec(pool, conn, fake, client, preset, settings):
    fast = settings.model_copy(
        update={"notifier_poll_seconds": 0.05, "notifier_backoff_max_seconds": 0.1}
    )
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 1, 90)
    stop = asyncio.Event()
    task = asyncio.create_task(run_notifier(fast, pool, client, stop, usage=StubUsage(LOW)))
    try:
        for _ in range(100):
            if row(conn, a)[0] == "handled":
                break
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert row(conn, a)[:2] == ("handled", "started")
    assert len(created(fake)) == 1


@pytest.mark.parametrize(
    ("spec_status", "reason"),
    [("review", "spec_not_approved"), ("in_progress", "spec_in_progress")],
)
async def test_invalid_spec_approval_row_is_removed_not_started(
    pool, conn, fake, client, preset, spec_status, reason
):
    spec_id, a, _ = await queued(pool, "a", preset)
    _, b, _ = await queued(pool, "b2", preset)
    await configure(pool, "a", 5, 90)
    conn.execute("UPDATE specs SET status = %s WHERE id = %s", (spec_status, spec_id))
    assert await run(pool, client) is True
    assert row(conn, a) == ("removed", None, None, None, reason)
    assert not created(fake)
    assert events(conn, spec_id, "implementation_trigger_removed") == [
        {"start_id": a, "reason": reason}
    ]
    assert row(conn, b)[0] == "queued"


@pytest.mark.parametrize("spec_status", ["approved", "in_progress"])
async def test_answer_start_resumes_with_project_default_preset(
    pool, conn, fake, client, spec_status
):
    default = str(fake.add_preset("dflt", project="a").id)
    spec_id, a, gate_id = await queued(pool, "a", None, gate=True, trigger="unblock")
    conn.execute("UPDATE specs SET status = %s WHERE id = %s", (spec_status, spec_id))
    await configure(pool, "a", 2, 90)
    async with pool.connection() as c:
        await patch_settings(c, "a", {"preset_id": default})
    assert await run(pool, client) is True
    (session,) = created(fake)
    assert session["preset_id"] == default
    assert session["spec_key"] == spec_key(spec_id)
    assert session["spec_trigger"] == "unblocked"


async def test_blocked_approved_spec_start_is_kept(pool, conn, fake, client, preset):
    spec_id, a, _ = await queued(pool, "a", preset)
    conn.execute(
        "UPDATE specs SET status = 'blocked', previous_status = 'approved' WHERE id = %s",
        (spec_id,),
    )
    await configure(pool, "a", 5, 90)
    assert await run(pool, client) is True
    assert row(conn, a)[:2] == ("handled", "started")


async def test_disabled_project_holds_and_starts_after_enable(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, 90)
    async with pool.connection() as c:
        await patch_settings(c, "a", {"enabled": False})
    assert await run(pool, client) is False
    assert row(conn, a)[:4] == ("queued", None, 1, "autostart_off")
    assert not created(fake)
    async with pool.connection() as c:
        got = await patch_settings(c, "a", {"enabled": True})
    assert (got.max_active_sessions, got.max_usage_pct) == (2, 90)
    assert await run(pool, client) is True
    assert row(conn, a)[:2] == ("handled", "started")


async def test_enabled_with_a_limit_unset_holds(pool, conn, fake, client, preset):
    _, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 2, None)
    assert await run(pool, client) is False
    assert row(conn, a)[3] == "autostart_off"
    assert not created(fake)


@pytest.mark.parametrize(("spec_status", "requeued"), [("approved", True), ("in_progress", False)])
async def test_nudged_start_of_ended_owner_requeues_only_while_approved(
    pool, conn, fake, client, preset, spec_status, requeued
):
    spec_id, a, _ = await queued(pool, "a", preset)
    owner = add_session(fake, "a", desired="stopped")
    conn.execute(
        "UPDATE spec_starts SET status = 'handled', mode = 'nudged', position = NULL,"
        " owner_session = %s, finished_at = now() WHERE id = %s",
        (owner, a),
    )
    conn.execute(
        "UPDATE specs SET status = %s, assignee_session = %s, assignee_slug = 'x' WHERE id = %s",
        (spec_status, owner, spec_id),
    )
    await run(pool, client)
    status, mode = row(conn, a)[:2]
    assignee = conn.execute(
        "SELECT assignee_session FROM specs WHERE id = %s", (spec_id,)
    ).fetchone()[0]
    if requeued:
        assert (status, mode, assignee) == ("queued", None, None)
    else:
        # the ended owner's in_progress spec is released instead (S-269), its start stays
        assert (status, mode, assignee) == ("handled", "nudged", None)


async def test_queue_is_ordered_by_spec_id_and_manual_move_wins(pool, conn, fake, client, preset):
    low, mid, high = [
        (await queued(pool, name, preset, enqueue=False))[:2] for name in ("a5", "a12", "a30")
    ]
    async with pool.connection() as c:
        for _, start_id in (high, low, mid):
            await repo.enqueue(c, start_id, None)
        assert [r["spec_id"] for r in await repo.list_queue(c, USER, "a")] == [
            low[0],
            mid[0],
            high[0],
        ]
        assert (await repo.queue_head(c, "a")).spec_id == low[0]
        await repo.move(c, high[1], position=1, before=None)
        assert (await repo.queue_head(c, "a")).spec_id == high[0]


async def test_requeued_nudged_low_spec_id_becomes_head(pool, conn, fake, client, preset):
    low, low_start, _ = await queued(pool, "a5", preset, enqueue=False)
    await queued(pool, "a30", preset)
    async with pool.connection() as c:
        await c.execute(
            "UPDATE spec_starts SET status = 'handled', mode = 'nudged', finished_at = now()"
            " WHERE id = %s",
            (low_start,),
        )
        await c.execute("UPDATE specs SET status = 'approved' WHERE id = %s", (low,))
        assert await repo.requeue_nudged(c, low_start, low, "a")
        assert (await repo.queue_head(c, "a")).spec_id == low


async def working(pool, owner: str, blocked: bool = False) -> tuple[int, int, int]:
    """An in_progress spec (blocked over it with `blocked`) assigned to `owner`, whose step 1 the
    owner claimed and step 2 is open: (spec, step 1, step 2)."""
    async with pool.connection() as conn:
        status, previous = ("blocked", "in_progress") if blocked else ("in_progress", None)
        cur = await conn.execute(
            "INSERT INTO specs (name, title, project, created_by_kind, status, previous_status,"
            " assignee_session, assignee_slug) VALUES ('w', 't', 'a', 'user', %s, %s, %s, 'x')"
            " RETURNING id",
            (status, previous, owner),
        )
        spec_id = (await cur.fetchone())[0]
        steps = []
        for n, (state, assignee) in enumerate((("in_progress", owner), ("open", None)), 1):
            cur = await conn.execute(
                "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, project, step,"
                " assignee_session) VALUES ('s', 'task', %s, 'user', %s, 'a', %s, %s)"
                " RETURNING id",
                (state, spec_id, n, assignee),
            )
            steps.append((await cur.fetchone())[0])
    return spec_id, *steps


def spec_state(conn, spec_id) -> tuple:
    return conn.execute(
        "SELECT status, previous_status, assignee_session FROM specs WHERE id = %s", (spec_id,)
    ).fetchone()


def task_state(conn, task_id) -> tuple:
    return conn.execute(
        "SELECT status, assignee_session FROM tasks WHERE id = %s", (task_id,)
    ).fetchone()


def spec_starts_of(conn, spec_id) -> list[tuple]:
    return conn.execute(
        "SELECT trigger, status FROM spec_starts WHERE spec_id = %s ORDER BY id", (spec_id,)
    ).fetchall()


@pytest.mark.parametrize(
    ("owner_state", "blocked"), [("gone", False), ("stopped", False), ("stopped", True)]
)
async def test_in_progress_spec_of_ended_session_returns_to_approved(
    pool, conn, fake, client, owner_state, blocked
):
    add_session(fake, "a")  # an unrelated live session: the list is not empty
    owner = str(uuid.uuid4()) if owner_state == "gone" else add_session(fake, "a", "stopped")
    spec_id, claimed, waiting = await working(pool, owner, blocked)
    assert await run(pool, client) is True
    expected = ("blocked", "approved", None) if blocked else ("approved", None, None)
    starts = [] if blocked else [("unblock", "new")]  # a blocked spec starts at unblock (S-140)
    assert spec_state(conn, spec_id) == expected
    assert task_state(conn, claimed) == ("open", None)
    assert task_state(conn, waiting) == ("open", None)
    assert spec_starts_of(conn, spec_id) == starts
    (detail,) = events(conn, spec_id, "spec_updated")
    assert detail["by"] == "session_ended" and detail["status"]["to"] == "approved"
    assert await run(pool, client) is False


@pytest.mark.parametrize("live", ["assignee", "step_assignee", "impl_slug"])
async def test_live_session_keeps_spec_in_progress(pool, conn, fake, client, live):
    owner = add_session(fake, "a", "stopped" if live != "assignee" else "active")
    spec_id, claimed, _ = await working(pool, owner)
    if live == "step_assignee":
        other = add_session(fake, "a")
        conn.execute("UPDATE tasks SET assignee_session = %s WHERE id = %s", (other, claimed))
    elif live == "impl_slug":
        fake.sessions[add_session(fake, "a")]["slug"] = start_slug(spec_id, 1)
    await run(pool, client)
    assert spec_state(conn, spec_id)[0] == "in_progress"
    assert spec_starts_of(conn, spec_id) == []


async def test_failing_session_list_releases_nothing(pool, conn, fake, client):
    owner = add_session(fake, "a", "stopped")
    spec_id, claimed, _ = await working(pool, owner)
    fake.fail_next("list_sessions", 503)
    await run(pool, client)
    assert spec_state(conn, spec_id) == ("in_progress", None, owner)
    assert task_state(conn, claimed) == ("in_progress", owner)
    assert spec_starts_of(conn, spec_id) == []


async def test_empty_session_list_releases_nothing(pool, conn, fake, client):
    owner = str(uuid.uuid4())
    spec_id, *_ = await working(pool, owner)
    await run(pool, client)
    assert spec_state(conn, spec_id) == ("in_progress", None, owner)
    assert spec_starts_of(conn, spec_id) == []


@pytest.mark.parametrize("case", ["missing_from_list", "lookup_fails"])
async def test_unconfirmed_end_releases_nothing(pool, conn, fake, client, monkeypatch, case):
    add_session(fake, "a")  # an unrelated live session: the list is not empty
    owner = add_session(fake, "a") if case == "missing_from_list" else str(uuid.uuid4())
    spec_id, claimed, _ = await working(pool, owner)
    listed = client.list_sessions

    async def partial():
        return [s for s in await listed() if str(s.id) != owner]

    monkeypatch.setattr(client, "list_sessions", partial)
    if case == "lookup_fails":
        fake.fail_next("get_session", 503)
    await run(pool, client)
    assert spec_state(conn, spec_id) == ("in_progress", None, owner)
    assert task_state(conn, claimed) == ("in_progress", owner)
    assert spec_starts_of(conn, spec_id) == []


@pytest.mark.parametrize("change", ["step_claimed", "assignee_changed"])
async def test_release_after_stale_snapshot_changes_nothing(pool, conn, change):
    owner = str(uuid.uuid4())
    spec_id, claimed, waiting = await working(pool, owner)
    async with pool.connection() as c:
        ((_, assignee, ended),) = await in_progress_specs(c)
        newcomer = str(uuid.uuid4())
        if change == "step_claimed":
            await c.execute(
                "UPDATE tasks SET status = 'in_progress', assignee_session = %s WHERE id = %s",
                (newcomer, waiting),
            )
        else:
            await c.execute(
                "UPDATE specs SET assignee_session = %s WHERE id = %s", (newcomer, spec_id)
            )
        actor = Actor(kind="agent", slug="session_ended")
        assert await release_in_progress(c, actor, spec_id, assignee, ended) is False
    assert spec_state(conn, spec_id)[:2] == ("in_progress", None)
    assert task_state(conn, claimed) == ("in_progress", owner)
    assert spec_starts_of(conn, spec_id) == []


async def test_queued_start_whose_spec_gained_a_live_owner_creates_no_session(
    pool, conn, fake, client, preset
):
    spec_id, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 5, 90)
    owner = add_session(fake, "a")
    conn.execute("UPDATE specs SET assignee_session = %s WHERE id = %s", (owner, spec_id))
    assert await run(pool, client) is True
    assert created(fake) == []
    assert fake.sessions[owner]["spec_key"] == spec_key(spec_id)
    assert row(conn, a)[:2] == ("handled", "nudged")
    assert events(conn, spec_id, "implementation_skipped") == [
        {"reason": "live_owner", "session": owner}
    ]


@pytest.mark.parametrize("owner_state", ["ended", "gone"])
async def test_queued_start_whose_recorded_owner_is_dead_creates_a_session(
    pool, conn, fake, client, preset, owner_state
):
    spec_id, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 5, 90)
    owner = add_session(fake, "a", "ended" if owner_state == "ended" else "active")
    if owner_state == "gone":
        del fake.sessions[owner]
    conn.execute("UPDATE specs SET assignee_session = %s WHERE id = %s", (owner, spec_id))
    assert await run(pool, client) is True
    assert len(created(fake)) == 1
    assert row(conn, a)[:2] == ("handled", "started")


async def test_liveness_lookup_failure_on_the_queue_recheck_requeues_without_a_session(
    pool, conn, fake, client, preset
):
    spec_id, a, _ = await queued(pool, "a", preset)
    await configure(pool, "a", 5, 90)
    owner = add_session(fake, "a")
    conn.execute("UPDATE specs SET assignee_session = %s WHERE id = %s", (owner, spec_id))
    fake.fail_next("get_session", 503)
    await run(pool, client)
    assert created(fake) == []
    assert row(conn, a)[:4] == ("queued", None, 1, "orchestrator_unavailable")


async def test_in_progress_leftover_without_session_and_with_live_owner_creates_none(
    pool, conn, fake, client, preset
):
    spec_id, a, _ = await queued(pool, "a", preset)
    async with pool.connection() as c:
        assert await repo.begin_start(c, a, start_slug(spec_id, 1), preset)
    owner = add_session(fake, "a")
    conn.execute("UPDATE specs SET assignee_session = %s WHERE id = %s", (owner, spec_id))
    assert await run(pool, client) is True
    assert created(fake) == []
    assert row(conn, a)[:2] == ("handled", "nudged")


async def assigned_pair(pool, owner: str) -> tuple[int, int]:
    """A review spec and an open task, both assigned to `owner`: (spec, task)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO specs (name, title, project, created_by_kind, status, assignee_session,"
            " assignee_slug) VALUES ('r', 't', 'a', 'user', 'review', %s, 'x') RETURNING id",
            (owner,),
        )
        spec_id = (await cur.fetchone())[0]
        cur = await conn.execute(
            "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, project,"
            " assignee_session) VALUES ('t', 'task', 'open', 'user', %s, 'a', %s) RETURNING id",
            (spec_id, owner),
        )
        return spec_id, (await cur.fetchone())[0]


def assignees(conn, spec_id, task_id) -> tuple:
    return (
        conn.execute("SELECT assignee_session FROM specs WHERE id = %s", (spec_id,)).fetchone()[0],
        conn.execute("SELECT assignee_session FROM tasks WHERE id = %s", (task_id,)).fetchone()[0],
    )


def clear_events(conn) -> list[tuple]:
    return conn.execute(
        "SELECT spec_id, task_id, kind, detail FROM events"
        " WHERE kind IN ('spec_updated', 'updated') ORDER BY id"
    ).fetchall()


@pytest.mark.parametrize("owner_state", ["gone", "stopped"])
async def test_ended_session_assignments_are_cleared(pool, conn, fake, client, owner_state):
    add_session(fake, "a")  # an unrelated live session: the list is not empty
    owner = str(uuid.uuid4()) if owner_state == "gone" else add_session(fake, "a", "stopped")
    spec_id, task_id = await assigned_pair(pool, owner)
    assert await run(pool, client) is True
    assert assignees(conn, spec_id, task_id) == (None, None)
    assert clear_events(conn) == [
        (spec_id, None, "spec_updated", {"fields": ["assignee_session"], "by": "session_ended"}),
        (None, task_id, "updated", {"fields": ["assignee_session"]}),
    ]
    assert conn.execute(
        "SELECT project, actor_kind FROM hook_events WHERE spec = %s AND kind = 'spec_updated'",
        (spec_key(spec_id),),
    ).fetchall() == [("a", "agent")]
    assert conn.execute("SELECT version FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == 2
    assert conn.execute(
        "SELECT detail FROM hook_events WHERE task = %s AND kind = 'task_updated'",
        (f"T-{task_id}",),
    ).fetchall() == [("assignee",)]
    assert await run(pool, client) is False


async def test_live_session_assignments_are_kept(pool, conn, fake, client):
    owner = add_session(fake, "a")
    spec_id, task_id = await assigned_pair(pool, owner)
    await run(pool, client)
    assert assignees(conn, spec_id, task_id) == (owner, owner)
    assert clear_events(conn) == []


@pytest.mark.parametrize("case", ["list_fails", "confirm_fails", "empty_list"])
async def test_unconfirmed_end_clears_no_assignment(pool, conn, fake, client, case):
    if case != "empty_list":
        add_session(fake, "a")
    owner = str(uuid.uuid4())
    spec_id, task_id = await assigned_pair(pool, owner)
    if case != "empty_list":
        fake.fail_next("list_sessions" if case == "list_fails" else "get_session", 503)
    await run(pool, client)
    assert assignees(conn, spec_id, task_id) == (owner, owner)
    assert clear_events(conn) == []


async def test_archived_spec_assignment_is_kept(pool, conn, fake, client):
    add_session(fake, "a")
    owner = str(uuid.uuid4())
    spec_id, task_id = await assigned_pair(pool, owner)
    conn.execute("UPDATE specs SET status = 'archived' WHERE id = %s", (spec_id,))
    await run(pool, client)
    assert assignees(conn, spec_id, task_id) == (owner, None)


async def test_in_progress_spec_other_tasks_are_swept_but_its_step_is_left(
    pool, conn, fake, client
):
    """The step of the dead owner stays with `_release_abandoned` (here it refuses: a live
    session holds step 2); the gate task is swept."""
    live = add_session(fake, "a")
    owner = str(uuid.uuid4())
    spec_id, step1, step2 = await working(pool, owner)
    conn.execute(
        "UPDATE tasks SET status = 'in_progress', assignee_session = %s WHERE id = %s",
        (live, step2),
    )
    async with pool.connection() as c:
        cur = await c.execute(
            "INSERT INTO tasks (title, kind, status, created_by_kind, spec_id, project,"
            " assignee_session) VALUES ('g', 'task', 'open', 'user', %s, 'a', %s) RETURNING id",
            (spec_id, owner),
        )
        gate = (await cur.fetchone())[0]
    await run(pool, client)
    assert task_state(conn, gate) == ("open", None)
    assert task_state(conn, step1) == ("in_progress", owner)
    assert spec_state(conn, spec_id) == ("in_progress", None, owner)


@pytest.mark.parametrize("kind", ["spec", "task"])
async def test_clear_does_not_overwrite_a_reassigned_row(pool, conn, kind):
    owner, other = str(uuid.uuid4()), str(uuid.uuid4())
    spec_id, task_id = await assigned_pair(pool, other)  # reassigned after the snapshot
    async with pool.connection() as c:
        if kind == "spec":
            assert not await clear_assignee(c, spec_id, owner)
        else:
            assert not await _clear_task_assignee(c, task_id, owner)
    assert assignees(conn, spec_id, task_id) == (other, other)
    assert clear_events(conn) == []
