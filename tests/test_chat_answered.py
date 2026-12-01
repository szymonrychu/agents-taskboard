"""Decisions and approvals recorded already answered in chat (S-181): no notice, no auto-approve."""

import pytest
from test_api_steps import add_task, approve, make_spec
from test_api_tasks import TASKS, agent, create
from test_approvals import ask_approval
from test_decisions import ask
from test_scope import ORCH, orchestrator

from agents_taskboard.api.app import PREFIX
from agents_taskboard.projects import ProjectLookup

REF = "m4211"


@pytest.fixture(autouse=True)
def fake_projects(service_client, web_client, delegate_client):
    for client in (service_client, web_client, delegate_client):
        client.app.state.projects = ProjectLookup(ORCH, "t", transport=orchestrator())


def state(conn, did):
    return conn.execute(
        "SELECT status, answer, note, answered_via, answer_ref, answered_at IS NOT NULL"
        " FROM decisions WHERE id = %s",
        (did,),
    ).fetchone()


@pytest.mark.parametrize(
    ("answer", "stored"),
    [("no", {"choice": 1, "label": "no"}), ("go sideways", {"text": "go sideways"})],
)
async def test_question_recorded_answered_in_chat(service_client, conn, answer, stored):
    key = (await create(service_client))["key"]
    r = await ask(service_client, key, answered={"answer": answer, "answer_ref": REF, "note": "n"})
    assert r.status_code == 201, r.text
    assert (r.json()["status"], r.json()["answered_via"]) == ("answered", "chat")
    assert state(conn, r.json()["id"]) == ("answered", stored, "n", "chat", REF, True)
    kinds = [e[0] for e in conn.execute("SELECT kind FROM events ORDER BY id").fetchall()]
    assert kinds.count("decision_answered") == 1
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 0
    task = (await service_client.get(f"{TASKS}/{key}", headers=agent())).json()
    assert task["open_decisions"] == 0 and task["blocked"] is False


async def test_question_chat_replay_is_idempotent(service_client, conn):
    key = (await create(service_client))["key"]
    body = {"answer": "yes", "answer_ref": REF}
    first = await ask(service_client, key, client_key="k", answered=body)
    again = await ask(service_client, key, client_key="k", answered=body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["id"] == again.json()["id"]
    n = conn.execute("SELECT count(*) FROM events WHERE kind = 'decision_answered'").fetchone()[0]
    assert n == 1


@pytest.mark.parametrize("bad", [{"answer": "yes"}, {"answer": "yes", "answer_ref": "x" * 201}])
async def test_chat_answer_needs_ref(service_client, bad):
    key = (await create(service_client))["key"]
    assert (await ask(service_client, key, answered=bad)).status_code == 422


@pytest.mark.parametrize(("verdict", "label"), [("go", "Go"), ("no_go", "No-go")])
async def test_approval_recorded_answered_in_chat(service_client, web_client, conn, verdict, label):
    key = (await create(service_client))["key"]
    r = await ask_approval(
        service_client, key, answered={"verdict": verdict, "answer_ref": REF, "note": "ok"}
    )
    assert r.status_code == 201, r.text
    did = r.json()["id"]
    status, answer, note, via, ref, _ = state(conn, did)
    assert (status, answer["label"], note, via, ref) == ("answered", label, "ok", "chat", REF)
    assert conn.execute("SELECT count(*) FROM notices").fetchone()[0] == 0
    for st in ("open", "answered"):
        r = await web_client.get(f"{PREFIX}/approvals?status={st}")
        assert [i["id"] for i in r.json()["items"]] == ([did] if st == "answered" else [])


async def test_spec_with_chat_answered_questions_is_approvable(service_client):
    key = await make_spec(service_client)
    own = await add_task(service_client, key)
    r = await ask(service_client, own, answered={"answer": "yes", "answer_ref": REF})
    assert r.status_code == 201, r.text
    assert (await approve(service_client, key)).status_code == 200


async def test_chat_answer_does_not_auto_approve_spec(service_client):
    key = await make_spec(service_client)
    own = await add_task(service_client, key)
    await ask(service_client, own, answered={"answer": "yes", "answer_ref": REF})
    r = await service_client.get(f"{PREFIX}/specs/{key}", headers=agent())
    assert r.json()["status"] != "approved"


async def test_without_answered_decision_stays_open(service_client, conn):
    key = (await create(service_client))["key"]
    r = await ask(service_client, key)
    assert state(conn, r.json()["id"])[:5] == ("open", None, None, None, None)
