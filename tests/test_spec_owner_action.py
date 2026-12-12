"""Spec hold while the gate task carries `blocked:owner-action` (S-306): no start per answer,
one start when a Go approval or the label removal ends the hold."""

import uuid

import pytest
from test_api_steps import ask, seed_steps
from test_api_tasks import TASKS, agent
from test_approvals import ask_approval
from test_scope import ORCH, orchestrator
from test_spec_blocked import answer, approved_spec, asker_of, spec, starts, view

from agents_taskboard.api.actors import Actor
from agents_taskboard.api.app import PREFIX
from agents_taskboard.db.blocked import OWNER_ACTION_LABEL
from agents_taskboard.db.decisions import expire_approvals
from agents_taskboard.db.steps import release_in_progress
from agents_taskboard.projects import ProjectLookup

HOLD = [OWNER_ACTION_LABEL]


@pytest.fixture(autouse=True)
def fake_projects(service_client, web_client, delegate_client):
    for client in (service_client, web_client, delegate_client):
        client.app.state.projects = ProjectLookup(ORCH, "t", transport=orchestrator())


async def label(client, task, labels):
    version = (await client.get(f"{TASKS}/{task}", headers=agent())).json()["version"]
    r = await client.patch(
        f"{TASKS}/{task}", json={"version": version, "labels": labels}, headers=agent()
    )
    assert r.status_code == 200, r.text


async def go(web_client, decision_id, verdict="go"):
    r = await web_client.post(
        f"{PREFIX}/approvals/answer", json={"items": [{"id": decision_id, "verdict": verdict}]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["result"] == "answered"


def handle(conn) -> None:
    conn.execute("UPDATE spec_starts SET status = 'handled', mode = 'started' WHERE status = 'new'")


def labels_of(conn, task) -> list[str]:
    return conn.execute("SELECT labels FROM tasks WHERE id = %s", (int(task[2:]),)).fetchone()[0]


async def held_with_approval(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await label(service_client, task, HOLD)
    aid = (await ask_approval(service_client, task)).json()["id"]
    return key, task, aid


async def test_label_on_gate_task_blocks_spec(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await label(service_client, task, HOLD)
    assert view(await spec(web_client, key)) == ("blocked", "approved", 0, 0)
    assert len(starts(conn)) == 1


async def test_answers_while_held_queue_no_start(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await label(service_client, task, HOLD)
    for i in range(3):
        await answer(web_client, task, await ask(service_client, task, f"Q{i}?"))
        handle(conn)
        assert view(await spec(web_client, key))[0] == "blocked"
        assert len(starts(conn)) == 1


async def test_session_end_while_held_queues_no_start(service_client, web_client, conn, pool):
    key, task = await approved_spec(service_client, web_client, conn)
    spec_id = int(key[2:])
    owner = str(uuid.uuid4())
    conn.execute(
        "UPDATE specs SET status = 'in_progress', assignee_session = %s, assignee_slug = 'x'"
        " WHERE id = %s",
        (owner, spec_id),
    )
    await label(service_client, task, HOLD)
    assert view(await spec(web_client, key))[0] == "blocked"
    async with pool.connection() as aconn:
        actor = Actor(kind="agent", slug="session_ended")
        assert await release_in_progress(aconn, actor, spec_id, owner, [])
    assert view(await spec(web_client, key))[0] == "blocked"
    assert len(starts(conn)) == 1


async def test_go_clears_label_and_queues_one_start(service_client, web_client, conn):
    key, task, aid = await held_with_approval(service_client, web_client, conn)
    await go(web_client, aid)
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert starts(conn)[-1] == ("unblock", "new", asker_of(conn, aid))
    assert len(starts(conn)) == 2
    assert OWNER_ACTION_LABEL not in labels_of(conn, task)
    row = conn.execute(
        "SELECT count(*) FROM events WHERE task_id = %s AND kind = 'labels_changed'"
        " AND detail ->> 'by' = 'approval_go'",
        (int(task[2:]),),
    ).fetchone()
    assert row[0] == 1


async def test_no_go_keeps_hold(service_client, web_client, conn):
    key, task, aid = await held_with_approval(service_client, web_client, conn)
    await go(web_client, aid, "no_go")
    assert view(await spec(web_client, key))[0] == "blocked"
    assert OWNER_ACTION_LABEL in labels_of(conn, task)
    assert len(starts(conn)) == 1


async def test_expiry_while_held_queues_no_start(service_client, web_client, conn, pool):
    key, task, aid = await held_with_approval(service_client, web_client, conn)
    conn.execute(
        "UPDATE decisions SET expires_at = now() - interval '1 second' WHERE id = %s", (aid,)
    )
    async with pool.connection() as aconn:
        assert await expire_approvals(aconn) == 1
    assert view(await spec(web_client, key))[0] == "blocked"
    assert len(starts(conn)) == 1


async def test_label_removal_unblocks_and_queues_start(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await label(service_client, task, HOLD)
    await label(service_client, task, [])
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    last = starts(conn)[-1]
    assert last[:2] == ("unblock", "new")
    assert last[2] is None
    assert len(starts(conn)) == 2


async def test_label_removal_with_open_approval_keeps_block(service_client, web_client, conn):
    key, task, _ = await held_with_approval(service_client, web_client, conn)
    await label(service_client, task, [])
    assert view(await spec(web_client, key)) == ("blocked", "approved", 0, 1)
    assert len(starts(conn)) == 1


async def test_label_on_step_task_does_not_hold(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    steps = await seed_steps(service_client, key)
    await label(service_client, steps[0], HOLD)
    assert view(await spec(web_client, key))[0] == "approved"


async def test_other_label_change_does_not_move_block(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await label(service_client, task, ["foo"])
    assert view(await spec(web_client, key))[0] == "approved"
    n = conn.execute(
        "SELECT count(*) FROM events WHERE spec_id = %s AND kind = 'spec_blocked'",
        (int(key[2:]),),
    ).fetchone()[0]
    assert n == 0


async def test_s293_replay_one_respawn(service_client, web_client, conn, pool):
    key, task, aid = await held_with_approval(service_client, web_client, conn)
    conn.execute(
        "UPDATE decisions SET expires_at = now() - interval '1 second' WHERE id = %s", (aid,)
    )
    async with pool.connection() as aconn:
        assert await expire_approvals(aconn) == 1
    handle(conn)
    for i in range(3):
        await answer(web_client, task, await ask(service_client, task, f"Round {i}?"))
        handle(conn)
    assert len(starts(conn)) == 1
    await label(service_client, task, [])
    assert len(starts(conn)) == 2
    assert starts(conn)[-1][:2] == ("unblock", "new")
