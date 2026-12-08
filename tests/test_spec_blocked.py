"""Spec "blocked" (S-140 Q12-Q14) and the start queued when a spec unblocks (Q8)."""

import pytest
from test_api_steps import ask, make_spec
from test_api_tasks import TASKS, agent, create
from test_approvals import ask_approval
from test_decisions import WITHDRAW
from test_scope import ORCH, orchestrator

from agents_taskboard.api.app import PREFIX
from agents_taskboard.db.decisions import expire_approvals
from agents_taskboard.projects import ProjectLookup

SPECS = f"{PREFIX}/specs"


@pytest.fixture(autouse=True)
def fake_projects(service_client, web_client, delegate_client):
    for client in (service_client, web_client, delegate_client):
        client.app.state.projects = ProjectLookup(ORCH, "t", transport=orchestrator())


async def spec(client, key) -> dict:
    r = await client.get(f"{SPECS}/{key}")
    assert r.status_code == 200, r.text
    return r.json()


def view(s: dict) -> tuple:
    return s["status"], s["previous_status"], s["open_questions"], s["pending_approvals"]


async def setup(service_client) -> tuple[str, str]:
    """A spec with one linked task; returns (spec key, task key)."""
    key = await make_spec(service_client)
    task = (await create(service_client, spec=key))["key"]
    return key, task


async def patch(client, key, status, headers=None):
    version = (await spec(client, key))["version"]
    return await client.patch(
        f"{SPECS}/{key}", json={"version": version, "status": status}, headers=headers
    )


async def answer(client, task, decision):
    r = await client.post(f"{TASKS}/{task}/decisions/{decision}/answer", json={"choice": 0})
    assert r.status_code == 200, r.text


async def approved_spec(service_client, web_client, conn) -> tuple[str, str]:
    """An approved spec whose approval start is already handled."""
    key, task = await setup(service_client)
    assert (await patch(web_client, key, "approved")).status_code == 200
    conn.execute("UPDATE spec_starts SET status = 'handled', mode = 'started'")
    return key, task


def starts(conn) -> list[tuple]:
    return conn.execute(
        "SELECT trigger, status, owner_session FROM spec_starts ORDER BY id"
    ).fetchall()


async def test_question_blocks_draft_and_withdraw_restores(service_client, web_client):
    key, task = await setup(service_client)
    did = await ask(service_client, task)
    assert view(await spec(web_client, key)) == ("blocked", "draft", 1, 0)
    r = await service_client.post(
        f"{TASKS}/{task}/decisions/{did}/withdraw", json=WITHDRAW, headers=agent()
    )
    assert r.status_code == 200, r.text
    assert view(await spec(web_client, key)) == ("draft", None, 0, 0)


async def test_last_answer_on_blocked_draft_approves_and_records_transitions(
    service_client, web_client, conn
):
    key, task = await setup(service_client)
    await answer(web_client, task, await ask(service_client, task))
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    rows = conn.execute(
        "SELECT kind, detail -> 'status' FROM events WHERE spec_id = %s"
        " AND kind IN ('spec_blocked', 'spec_unblocked') ORDER BY id",
        (int(key[2:]),),
    ).fetchall()
    assert rows == [
        ("spec_blocked", {"from": "draft", "to": "blocked"}),
        ("spec_unblocked", {"from": "blocked", "to": "approved"}),
    ]


async def test_review_without_decisions_is_not_blocked(service_client, web_client):
    key, _ = await setup(service_client)
    assert (await patch(web_client, key, "review")).status_code == 200
    assert view(await spec(web_client, key)) == ("review", None, 0, 0)


async def test_review_with_open_question_is_blocked_over_review(service_client, web_client):
    key, task = await setup(service_client)
    await patch(web_client, key, "review")
    await ask(service_client, task)
    assert view(await spec(web_client, key)) == ("blocked", "review", 1, 0)


async def test_approval_kind_counts(service_client, web_client):
    key, task = await setup(service_client)
    assert (await ask_approval(service_client, task)).status_code == 201
    assert view(await spec(web_client, key)) == ("blocked", "draft", 0, 1)


async def test_decision_on_done_task_still_blocks(service_client, web_client, conn):
    key, task = await setup(service_client)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = %s", (int(task[2:]),))
    await ask(service_client, task)
    assert view(await spec(web_client, key))[:2] == ("blocked", "draft")


async def test_archived_is_never_blocked(service_client, web_client):
    key, task = await setup(service_client)
    await ask(service_client, task)
    assert (await patch(web_client, key, "archived")).status_code == 200
    assert view(await spec(web_client, key)) == ("archived", None, 1, 0)
    await ask(service_client, task, "another?")
    assert (await spec(web_client, key))["status"] == "archived"


async def test_nobody_sets_blocked(service_client, web_client):
    key, _ = await setup(service_client)
    for client, headers in ((service_client, agent()), (web_client, None)):
        r = await client.patch(
            f"{SPECS}/{key}", json={"version": 1, "status": "blocked"}, headers=headers
        )
        assert r.status_code == 422, r.text


async def test_list_filters_blocked(service_client, web_client):
    blocked, task = await setup(service_client)
    await ask(service_client, task)
    free = await make_spec(service_client, name="plan-b")
    for query in ("blocked=true", "status=blocked"):
        r = await web_client.get(f"{SPECS}?{query}")
        assert [s["key"] for s in r.json()["items"]] == [blocked], query
    r = await web_client.get(f"{SPECS}?blocked=false")
    assert [s["key"] for s in r.json()["items"]] == [free]


async def test_moving_the_task_to_another_spec_unblocks(service_client, web_client):
    key, task = await setup(service_client)
    await ask(service_client, task)
    version = (await service_client.get(f"{TASKS}/{task}", headers=agent())).json()["version"]
    other = await make_spec(service_client, name="other")
    r = await service_client.patch(
        f"{TASKS}/{task}", json={"version": version, "spec": other}, headers=agent()
    )
    assert r.status_code == 200, r.text
    assert view(await spec(web_client, key)) == ("draft", None, 0, 0)


async def test_approve_review_with_open_question_stays_blocked(service_client, web_client, conn):
    key, task = await setup(service_client)
    await ask(service_client, task)
    await patch(web_client, key, "review")
    assert (await patch(web_client, key, "approved")).status_code == 200
    assert view(await spec(web_client, key)) == ("blocked", "approved", 1, 0)
    assert starts(conn) == []


async def test_approve_review_without_decisions_approves(service_client, web_client, conn):
    key, _ = await setup(service_client)
    await patch(web_client, key, "review")
    assert (await patch(web_client, key, "approved")).status_code == 200
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert starts(conn) == [("approval", "new", None)]


async def test_document_write_on_blocked_approved_returns_to_review(
    service_client, web_client, conn
):
    key, task = await approved_spec(service_client, web_client, conn)
    await ask(service_client, task)
    r = await web_client.put(
        f"{SPECS}/{key}/docs/plan.md", json={"body": "edited", "base_version": 1}
    )
    assert r.status_code == 201, r.text
    assert view(await spec(web_client, key)) == ("blocked", "review", 1, 0)


async def test_last_answer_on_approved_spec_queues_unblock_start(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    did = await ask(service_client, task)
    assert view(await spec(web_client, key)) == ("blocked", "approved", 1, 0)
    await answer(web_client, task, did)
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    asker = conn.execute("SELECT asking_session FROM decisions WHERE id = %s", (did,)).fetchone()
    assert starts(conn)[-1] == ("unblock", "new", asker[0])


async def test_answer_leaving_another_open_queues_nothing(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    first = await ask(service_client, task)
    assert (await ask_approval(service_client, task)).status_code == 201
    await answer(web_client, task, first)
    assert view(await spec(web_client, key)) == ("blocked", "approved", 0, 1)
    assert [s[0] for s in starts(conn)] == ["approval"]


async def test_answer_with_active_start_adds_no_duplicate(service_client, web_client, conn):
    key, task = await setup(service_client)
    await patch(web_client, key, "approved")
    did = await ask(service_client, task)
    await answer(web_client, task, did)
    assert starts(conn) == [("approval", "new", None)]


def asker_of(conn, decision_id) -> str:
    return conn.execute(
        "SELECT asking_session FROM decisions WHERE id = %s", (decision_id,)
    ).fetchone()[0]


async def test_answer_after_approval_while_blocked_queues_approval_start(
    service_client, web_client, conn
):
    key, task = await setup(service_client)
    did = await ask(service_client, task)
    assert (await patch(web_client, key, "approved")).status_code == 200
    assert starts(conn) == []
    await answer(web_client, task, did)
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert starts(conn) == [("approval", "new", asker_of(conn, did))]


async def test_withdraw_unblocking_approved_spec_queues_start(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    did = await ask(service_client, task)
    r = await service_client.post(
        f"{TASKS}/{task}/decisions/{did}/withdraw", json=WITHDRAW, headers=agent()
    )
    assert r.status_code == 200, r.text
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert starts(conn)[-1] == ("unblock", "new", asker_of(conn, did))


async def test_expiry_unblocking_approved_spec_queues_start(service_client, web_client, conn, pool):
    key, task = await approved_spec(service_client, web_client, conn)
    did = (await ask_approval(service_client, task)).json()["id"]
    conn.execute(
        "UPDATE decisions SET expires_at = now() - interval '1 second' WHERE id = %s", (did,)
    )
    async with pool.connection() as aconn:
        assert await expire_approvals(aconn) == 1
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert starts(conn)[-1] == ("unblock", "new", asker_of(conn, did))


async def test_moving_task_unblocking_approved_spec_queues_start(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await ask(service_client, task)
    version = (await service_client.get(f"{TASKS}/{task}", headers=agent())).json()["version"]
    other = await make_spec(service_client, name="other")
    r = await service_client.patch(
        f"{TASKS}/{task}", json={"version": version, "spec": other}, headers=agent()
    )
    assert r.status_code == 200, r.text
    assert view(await spec(web_client, key)) == ("approved", None, 0, 0)
    assert [s[:2] for s in starts(conn)] == [("approval", "handled"), ("unblock", "new")]


async def test_task_status_change_does_not_unblock(service_client, web_client, conn):
    key, task = await approved_spec(service_client, web_client, conn)
    await ask(service_client, task)
    version = (await service_client.get(f"{TASKS}/{task}", headers=agent())).json()["version"]
    r = await service_client.patch(
        f"{TASKS}/{task}", json={"version": version, "status": "done"}, headers=agent()
    )
    assert r.status_code == 200, r.text
    assert view(await spec(web_client, key)) == ("blocked", "approved", 1, 0)
    assert len(starts(conn)) == 1
