"""The hook-event outbox: rows queued with the write, delivered to the orchestrator route."""

import json

import httpx
import pytest
from helpers import SPECS, post_spec
from test_api_tasks import agent, create
from test_approvals import ask_approval
from test_decisions import ask, dec_url

from agents_taskboard.db.hook_events import claim_hook_event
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
            },
        )
    ]
    assert events(conn)[0][6] == "sent"
    assert await send_next_hook_event(pool, sender(handler), 0.05, 0.1) is None


async def test_notifier_drops_on_404(service_client, pool, conn):
    await make_spec(service_client)
    r = await send_next_hook_event(pool, sender(lambda req: httpx.Response(404)), 0.05, 0.1)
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
