"""The hook-event outbox: rows queued with the write, delivered to the orchestrator route."""

import json
import uuid

import httpx
import pytest
from helpers import SPECS, post_spec
from test_api_steps import make_spec as make_step_spec
from test_api_steps import put_steps, seed_steps, step
from test_api_tasks import S1, S2, TASKS, agent, create
from test_approvals import ask_approval
from test_autostart_queue import working
from test_decisions import ask, dec_url
from test_spec_blocked import answer
from test_spec_in_progress import approved_with_steps, claim

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.hook_events import claim_hook_event
from agents_taskboard.db.steps import in_progress_specs, release_in_progress
from agents_taskboard.notifier import HookEventSender, send_next_hook_event

pytestmark = pytest.mark.critical


def events(conn) -> list[tuple]:
    return conn.execute(
        "SELECT kind, project, spec, task, actor_kind, detail, status FROM hook_events ORDER BY id"
    ).fetchall()


async def make_spec(client, headers=None) -> str:
    r = await post_spec(client, json={"name": "s", "title": "t"}, headers=headers or agent())
    assert r.status_code == 201, r.text
    return r.json()["key"]


async def test_spec_create_enqueues_spec_created(service_client, conn):
    key = await make_spec(service_client)
    project = conn.execute("SELECT project FROM specs").fetchone()[0]
    assert events(conn) == [("spec_created", project, key, None, "agent", None, "pending")]


async def test_user_document_edit_enqueues_spec_updated(service_client, web_client, conn):
    key = await make_spec(service_client)
    r = await web_client.put(
        f"{SPECS}/{key}/docs/plan.md", json={"body": "user edit", "base_version": 1}
    )
    assert r.status_code == 201, r.text
    kinds = [(e[0], e[2], e[4]) for e in events(conn)]
    assert kinds == [("spec_created", key, "agent"), ("spec_updated", key, "user")]


async def test_agent_document_edit_carries_actor_agent(service_client, conn):
    key = await make_spec(service_client)
    r = await service_client.put(
        f"{SPECS}/{key}/docs/plan.md", json={"body": "y", "base_version": 1}, headers=agent()
    )
    assert r.status_code == 201, r.text
    assert [(e[0], e[4]) for e in events(conn)][-1] == ("spec_updated", "agent")


async def test_spec_patch_enqueues_spec_updated(service_client, web_client, conn):
    key = await make_spec(service_client)
    r = await web_client.patch(f"{SPECS}/{key}", json={"version": 1, "title": "new"})
    assert r.status_code == 200, r.text
    assert [(e[0], e[2], e[4]) for e in events(conn)][-1] == ("spec_updated", key, "user")


async def test_decision_answer_enqueues_decision_answered(service_client, web_client, conn):
    task = await create(service_client)
    d = await ask(service_client, task["key"])
    r = await web_client.post(dec_url(task["key"], d.json()["id"], "answer"), json={"choice": 0})
    assert r.status_code == 200, r.text
    (got,) = [e for e in events(conn) if e[0] == "decision_answered"]
    assert (got[0], got[2], got[3], got[4]) == (
        "decision_answered",
        task["spec"],
        task["key"],
        "user",
    )


async def test_approval_answer_enqueues_decision_answered(service_client, web_client, conn):
    task = await create(service_client)
    d = await ask_approval(service_client, task["key"])
    r = await web_client.post(dec_url(task["key"], d.json()["id"], "answer"), json={"choice": 0})
    assert r.status_code == 200, r.text
    assert ("decision_answered", task["key"]) in [(e[0], e[3]) for e in events(conn)]


async def test_ask_enqueues_nothing(service_client, conn):
    task = await create(service_client)
    await ask(service_client, task["key"])
    assert [e[0] for e in events(conn)] == ["spec_created"]


def sender(handler) -> HookEventSender:
    return HookEventSender("http://orch.test", "tok", transport=httpx.MockTransport(handler))


async def test_notifier_posts_body_and_marks_sent(service_client, pool, conn):
    key = await make_spec(service_client)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                request.headers["authorization"],
                json.loads(request.content),
            )
        )
        return httpx.Response(200, json={"fired": 1})

    assert await send_next_hook_event(pool, sender(handler), 0.05, 0.1) is True
    project = conn.execute("SELECT project FROM specs").fetchone()[0]
    assert seen == [
        (
            "POST",
            "/internal/v1/hook-events",
            "Bearer tok",
            {
                "kind": "spec_created",
                "project": project,
                "spec": key,
                "task": None,
                "actor_kind": "agent",
                "detail": None,
                "actor_session": S1,
            },
        )
    ]
    assert events(conn)[0][6] == "sent"
    assert await send_next_hook_event(pool, sender(handler), 0.05, 0.1) is None


@pytest.mark.parametrize("status", [404, 422])
async def test_notifier_drops_on_permanent_refusal(service_client, pool, conn, status):
    await make_spec(service_client)
    r = await send_next_hook_event(pool, sender(lambda req: httpx.Response(status)), 0.05, 0.1)
    assert r is True
    assert events(conn)[0][6] == "sent"


async def test_notifier_retries_on_5xx(service_client, pool, conn):
    await make_spec(service_client)
    r = await send_next_hook_event(pool, sender(lambda req: httpx.Response(503)), 60, 60)
    assert r is False
    assert events(conn)[0][6] == "pending"
    assert conn.execute("SELECT attempts FROM hook_events").fetchone()[0] == 1
    assert await send_next_hook_event(pool, sender(lambda req: httpx.Response(200)), 60, 60) is None


async def test_notifier_retries_on_connection_error(service_client, pool, conn):
    await make_spec(service_client)

    def boom(request):
        raise httpx.ConnectError("down")

    assert await send_next_hook_event(pool, sender(boom), 60, 60) is False
    assert events(conn)[0][6] == "pending"


async def test_claim_skips_a_locked_row(service_client, pool, conn):
    await make_spec(service_client)
    async with pool.connection() as a, pool.connection() as b, a.transaction():
        assert await claim_hook_event(a) is not None
        assert await claim_hook_event(b) is None


def updated(conn) -> int:
    sql = "SELECT count(*) FROM hook_events WHERE kind = 'spec_updated'"
    return conn.execute(sql).fetchone()[0]


async def test_one_edit_enqueues_one_spec_updated(service_client, web_client, conn):
    key = await make_spec(service_client)
    r = await web_client.patch(
        f"{SPECS}/{key}", json={"version": 1, "title": "n", "status": "review"}
    )
    assert r.status_code == 200, r.text
    assert updated(conn) == 1
    r = await web_client.put(
        f"{SPECS}/{key}/docs/plan.md", json={"body": "edit", "base_version": 1}
    )
    assert r.status_code == 201, r.text
    assert updated(conn) == 2
    r = await web_client.patch(f"{SPECS}/{key}", json={"version": 2, "status": "approved"})
    assert r.status_code == 200, r.text
    assert updated(conn) == 3


async def test_chat_answered_ask_enqueues_decision_answered(service_client, conn):
    task = await create(service_client)
    r = await ask(service_client, task["key"], answered={"answer": "yes", "answer_ref": "m1"})
    assert r.status_code == 201, r.text
    (got,) = [e for e in events(conn) if e[0] == "decision_answered"]
    assert (got[2], got[3], got[4]) == (task["spec"], task["key"], "user")


def task_events(conn) -> list[tuple]:
    return conn.execute(
        "SELECT project, task, actor_kind, actor_session, detail FROM hook_events"
        " WHERE kind = 'task_updated' ORDER BY id"
    ).fetchall()


async def patch_task(client, key, headers, **changes):
    r = await client.patch(f"{TASKS}/{key}", json={"version": 1, **changes}, headers=headers)
    assert r.status_code == 200, r.text


async def test_task_status_change_enqueues_one_task_updated(service_client, conn):
    task = await create(service_client)
    await patch_task(service_client, task["key"], agent(S2), status="in_progress", title="x")
    project = conn.execute("SELECT project FROM tasks").fetchone()[0]
    assert task_events(conn) == [(project, task["key"], "agent", S2, "status")]


async def test_task_assignee_change_enqueues_assignee(service_client, conn):
    task = await create(service_client)
    await patch_task(service_client, task["key"], agent(S2), assignee_session=S2)
    assert [(e[3], e[4]) for e in task_events(conn)] == [(S2, "assignee")]


async def test_task_title_change_enqueues_fields(service_client, conn):
    task = await create(service_client)
    await patch_task(service_client, task["key"], agent(S2), title="other")
    assert [(e[3], e[4]) for e in task_events(conn)] == [(S2, "fields")]


async def test_unchanged_patch_enqueues_nothing(service_client, conn):
    task = await create(service_client)
    await patch_task(service_client, task["key"], agent(S2), title=task["title"])
    assert task_events(conn) == []


async def test_task_comment_by_user_enqueues_comment_without_session(
    service_client, web_client, conn
):
    task = await create(service_client)
    r = await web_client.post(f"{TASKS}/{task['key']}/comments", json={"body": "hi"})
    assert r.status_code in (200, 201), r.text
    assert [(e[2], e[3], e[4]) for e in task_events(conn)] == [("user", None, "comment")]


async def test_step_claim_enqueues_status_with_actor_session(service_client, conn):
    spec = await make_step_spec(service_client)
    await seed_steps(service_client, spec)
    before = len(task_events(conn))
    r = await service_client.post(
        f"{SPECS}/{spec}/steps/next", headers=agent(S2), json={"claim": True}
    )
    assert r.status_code == 200, r.text
    assert [(e[2], e[3], e[4]) for e in task_events(conn)][before:] == [("agent", S2, "status")]


def assignee_notices(conn) -> list[tuple]:
    return conn.execute("SELECT session_id FROM notices WHERE reason = 'spec'").fetchall()


async def spec_assigned_to(service_client, session: str) -> tuple[str, str]:
    key = await make_step_spec(service_client)
    task = (await create(service_client, spec=key))["key"]
    r = await service_client.patch(
        f"{SPECS}/{key}", json={"version": 1, "assignee_session": session}, headers=agent(session)
    )
    assert r.status_code == 200, r.text
    return key, task


async def test_user_spec_patch_notifies_assignee(service_client, web_client, conn):
    key, _ = await spec_assigned_to(service_client, S2)
    assert assignee_notices(conn) == []
    r = await web_client.patch(f"{SPECS}/{key}", json={"version": 2, "title": "renamed"})
    assert r.status_code == 200, r.text
    assert assignee_notices(conn) == [(S2,)]


async def test_answer_on_linked_task_notifies_assignee(service_client, web_client, conn):
    key, task = await spec_assigned_to(service_client, S2)
    first = await ask(service_client, task)
    await ask(service_client, task, question="and then?")
    r = await web_client.post(dec_url(task, first.json()["id"], "answer"), json={"choice": 0})
    assert r.status_code == 200, r.text
    assert assignee_notices(conn) == [(S2,)]


async def test_answer_by_assignee_own_question_sends_no_spec_notice(
    service_client, web_client, conn
):
    key, task = await spec_assigned_to(service_client, S1)
    first = await ask(service_client, task, headers=agent(S1))
    await ask(service_client, task, headers=agent(S1), question="and then?")
    r = await web_client.post(dec_url(task, first.json()["id"], "answer"), json={"choice": 0})
    assert r.status_code == 200, r.text
    assert assignee_notices(conn) == []


async def test_answer_that_approves_the_spec_sends_no_spec_notice(service_client, web_client, conn):
    key, task = await spec_assigned_to(service_client, S2)
    d = await ask(service_client, task)
    r = await web_client.post(dec_url(task, d.json()["id"], "answer"), json={"choice": 0})
    assert r.status_code == 200, r.text
    status = (await web_client.get(f"{SPECS}/{key}")).json()["status"]
    assert status == "approved"
    assert assignee_notices(conn) == []


async def test_answer_that_unblocks_to_in_progress_sends_no_spec_notice(
    service_client, web_client, conn
):
    key, _ = await approved_with_steps(service_client, web_client)
    task = (await create(service_client, spec=key))["key"]
    did = await ask(service_client, task)
    await claim(service_client, key)
    conn.execute("UPDATE specs SET assignee_session = %s", (S2,))
    await answer(web_client, task, did.json()["id"])
    assert (await web_client.get(f"{SPECS}/{key}")).json()["status"] == "in_progress"
    assert assignee_notices(conn) == []


# -- task_updated from the remaining task writes (S-271) ---------------------------------------


async def test_task_write_precedence_status_beats_assignee(service_client, conn):
    task = await create(service_client)
    await patch_task(
        service_client, task["key"], agent(S2), status="in_progress", assignee_session=S2
    )
    assert [e[4] for e in task_events(conn)] == ["status"]


async def test_todo_replace_enqueues_todo_fields(service_client, conn):
    task = await create(service_client)
    r = await service_client.put(
        f"{TASKS}/{task['key']}/todo", json={"items": [{"text": "a"}]}, headers=agent(S2)
    )
    assert r.status_code == 200, r.text
    assert [(e[2], e[3], e[4]) for e in task_events(conn)] == [("agent", S2, "fields")]


async def test_todo_item_patch_enqueues_fields(service_client, conn):
    task = await create(service_client)
    url = f"{TASKS}/{task['key']}/todo"
    put = await service_client.put(url, json={"items": [{"text": "a"}]}, headers=agent())
    before = len(task_events(conn))
    r = await service_client.patch(
        f"{url}/{put.json()['todo'][0]['id']}", json={"status": "done"}, headers=agent(S2)
    )
    assert r.status_code == 200, r.text
    assert [(e[3], e[4]) for e in task_events(conn)][before:] == [(S2, "fields")]


async def test_dropped_step_enqueues_status_with_actor_session(service_client, conn):
    spec = await make_step_spec(service_client)
    await seed_steps(service_client, spec)
    before = len(task_events(conn))
    r = await put_steps(service_client, spec, [step(1)], 1, headers=agent(S2))
    assert r.status_code == 200, r.text
    assert [(e[2], e[3], e[4]) for e in task_events(conn)][before:] == [
        ("agent", S2, "status"),
        ("agent", S2, "status"),
    ]


async def test_release_in_progress_enqueues_status_per_reopened_step(pool, conn):
    owner = str(uuid.uuid4())
    spec_id, claimed, _ = await working(pool, owner)
    async with pool.connection() as c:
        ((_, assignee, ended),) = await in_progress_specs(c)
        assert await release_in_progress(
            c, Actor(kind="agent", slug="session_ended"), spec_id, assignee, ended
        )
    assert [(e[0], e[1], e[4]) for e in task_events(conn)] == [("a", f"T-{claimed}", "status")]
