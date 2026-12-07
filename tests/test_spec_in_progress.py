"""Spec status in_progress (S-182): the server sets it at the first step claim of an approved spec
(also under a block), nobody sets it by PATCH, archive clears it."""

import asyncio
import uuid

import psycopg
import pytest
from test_api_steps import ask, gate, make_spec, seed_steps, step
from test_api_tasks import S1, agent, create
from test_scope import ORCH, orchestrator
from test_spec_blocked import SPECS, answer, patch, spec, starts, view

from agents_taskboard.api.app import PREFIX
from agents_taskboard.projects import ProjectLookup


@pytest.fixture(autouse=True)
def fake_projects(service_client, web_client, delegate_client):
    for client in (service_client, web_client, delegate_client):
        client.app.state.projects = ProjectLookup(ORCH, "t", transport=orchestrator())


async def claim(client, key, session=S1):
    r = await client.post(f"{SPECS}/{key}/steps/next", json={"claim": True}, headers=agent(session))
    assert r.status_code == 200, r.text
    return r.json()["key"]


async def approved_with_steps(service_client, web_client, n: int = 2) -> tuple[str, list[str]]:
    key = await make_spec(service_client)
    keys = await seed_steps(service_client, key, [step(i) for i in range(1, n + 1)])
    assert (await patch(web_client, key, "approved")).status_code == 200
    return key, keys


async def in_progress_spec(service_client, web_client) -> str:
    key, _ = await approved_with_steps(service_client, web_client)
    await claim(service_client, key)
    return key


def transitions(conn, key) -> list[dict]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT detail FROM events WHERE spec_id = %s AND kind = 'spec_updated'"
            " AND detail -> 'status' ->> 'to' = 'in_progress' ORDER BY id",
            (int(key[2:]),),
        ).fetchall()
    ]


async def test_first_claim_moves_approved_spec_to_in_progress(service_client, web_client, conn):
    key, (k1, k2) = await approved_with_steps(service_client, web_client)
    version = (await spec(web_client, key))["version"]
    assert await claim(service_client, key) == k1
    s = await spec(web_client, key)
    assert (s["status"], s["version"]) == ("in_progress", version)
    assert await claim(service_client, key, str(uuid.uuid4())) == k2
    assert transitions(conn, key) == [
        {
            "fields": ["status"],
            "status": {"from": "approved", "to": "in_progress"},
            "by": "step_claimed",
            "step": k1,
        }
    ]


@pytest.mark.parametrize("status", ["draft", "review"])
async def test_claim_on_unapproved_spec_keeps_status(service_client, web_client, status):
    key = await make_spec(service_client)
    await seed_steps(service_client, key)
    if status != "draft":
        assert (await patch(web_client, key, status)).status_code == 200
    await claim(service_client, key)
    assert (await spec(web_client, key))["status"] == status


async def test_concurrent_claims_transition_once_without_deadlock(
    service_client, web_client, conn, db_url
):
    """Two claims that reach the spec lock together (released by a third holder at once) get
    distinct steps and one transition; share locks upgraded by both would deadlock here."""
    key, keys = await approved_with_steps(service_client, web_client)
    with psycopg.connect(db_url) as holder:
        holder.execute("SELECT 1 FROM specs WHERE id = %s FOR NO KEY UPDATE", (int(key[2:]),))
        claims = [asyncio.create_task(claim(service_client, key, str(uuid.uuid4()))) for _ in keys]
        for _ in range(100):
            waiting = conn.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()[0]
            if waiting == len(keys):
                break
            await asyncio.sleep(0.05)
        assert waiting == len(keys)
        holder.commit()
    claimed = await asyncio.gather(*claims)
    assert sorted(claimed) == sorted(keys)
    assert len(transitions(conn, key)) == 1
    assert (await spec(web_client, key))["status"] == "in_progress"


async def test_claim_under_block_then_last_answer_approves_and_queues_start(
    service_client, web_client, conn
):
    key, _ = await approved_with_steps(service_client, web_client)
    conn.execute("DELETE FROM spec_starts")  # an owner self-approval queues none (S-51 Q2)
    task = (await create(service_client, spec=key))["key"]
    did = await ask(service_client, task)
    await claim(service_client, key)
    assert view(await spec(web_client, key))[:2] == ("blocked", "in_progress")
    await answer(web_client, task, did)
    assert view(await spec(web_client, key))[:2] == ("approved", None)
    assert [s[:2] for s in starts(conn)] == [("approval", "new")]


async def test_nobody_sets_in_progress(service_client, web_client):
    key, _ = await approved_with_steps(service_client, web_client)
    version = (await spec(web_client, key))["version"]
    for client, headers in ((service_client, agent()), (web_client, None)):
        r = await client.patch(
            f"{SPECS}/{key}", json={"version": version, "status": "in_progress"}, headers=headers
        )
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "invalid_request"


async def test_approving_in_progress_spec_changes_nothing(service_client, web_client, conn):
    key = await in_progress_spec(service_client, web_client)
    before = await spec(web_client, key)
    count = len(starts(conn))
    assert (await patch(web_client, key, "approved")).status_code == 200
    after = await spec(web_client, key)
    assert (after["status"], after["version"]) == ("in_progress", before["version"])
    assert len(starts(conn)) == count


@pytest.mark.parametrize(
    ("blocked", "target", "expected"),
    [
        (False, "draft", ("draft", None)),
        (False, "archived", ("archived", None)),
        (True, "archived", ("archived", None)),
    ],
)
async def test_patch_moves_in_progress_spec(service_client, web_client, blocked, target, expected):
    key = await in_progress_spec(service_client, web_client)
    if blocked:
        await ask(service_client, (await create(service_client, spec=key))["key"])
        assert view(await spec(web_client, key))[:2] == ("blocked", "in_progress")
    assert (await patch(web_client, key, target)).status_code == 200
    assert view(await spec(web_client, key))[:2] == expected


async def test_document_write_keeps_in_progress(service_client, web_client):
    key = await in_progress_spec(service_client, web_client)
    r = await web_client.put(
        f"{SPECS}/{key}/docs/plan.md", json={"body": "edited", "base_version": 1}
    )
    assert r.status_code == 201, r.text
    assert (await spec(web_client, key))["status"] == "in_progress"


async def test_gate_of_in_progress_spec_reports_the_approval(service_client, web_client):
    key, _ = await approved_with_steps(service_client, web_client)
    approved = (await gate(service_client, key))["approved_versions"]
    await claim(service_client, key)
    g = await gate(service_client, key)
    assert (g["status"], g["approved"], g["approved_versions"]) == ("in_progress", True, approved)
    assert approved


async def test_summary_and_list_count_in_progress(service_client, web_client):
    key = await in_progress_spec(service_client, web_client)
    other = await make_spec(service_client, name="plan-b")
    await seed_steps(service_client, other)
    assert (await patch(web_client, other, "approved")).status_code == 200
    await claim(service_client, other)
    await ask(service_client, (await create(service_client, spec=other))["key"])
    r = await web_client.get(f"{PREFIX}/projects/summary")
    assert r.status_code == 200, r.text
    (row,) = r.json()
    assert row["specs"]["in_progress"] == 2
    r = await web_client.get(SPECS, params={"status": "in_progress"})
    assert r.status_code == 200, r.text
    assert [s["key"] for s in r.json()["items"]] == [key]
