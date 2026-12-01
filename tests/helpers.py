"""Shared test builders: valid new-spec documents and task creation through the API.

A new spec needs research.md (or research/<topic>.md), plan.md and a mermaid block in plan.md,
and a kind=task create needs a spec, so tests that only want a task or a spec use these."""

import uuid
from typing import Any

import httpx

from agents_taskboard.api.app import PREFIX

TASKS = f"{PREFIX}/tasks"
SPECS = f"{PREFIX}/specs"
MERMAID = "```mermaid\nflowchart TD\n  A --> B\n```\n"


def valid_docs(
    plan: str = "# Plan\n", extra: list[dict] | None = None, mermaid_first: bool = False
) -> list[dict]:
    """research.md plus a plan.md whose body is `plan` and a mermaid block, after it or (for
    tests that read the last section of `plan`) before it."""
    return [
        {"path": "research.md", "body": "# Research\n"},
        {
            "path": "plan.md",
            "body": f"{MERMAID}\n{plan}" if mermaid_first else f"{plan}\n{MERMAID}",
        },
        *(extra or []),
    ]


async def post_spec(client: httpx.AsyncClient, json: dict[str, Any], headers=None):
    """POST /specs with the required documents filled in when the body names none."""
    body = {"name": f"s-{uuid.uuid4().hex[:8]}", "title": "a spec", "docs": valid_docs(), **json}
    return await client.post(SPECS, json=body, headers=headers)


async def post_task(client: httpx.AsyncClient, json: dict[str, Any], headers=None):
    """POST /tasks; a kind=task body without a spec gets a fresh valid spec in the same project,
    created by the same caller. When that spec create fails (a project the caller may not use or
    that does not exist), the task goes without a spec and reports the project error itself."""
    body = dict(json)
    if body.get("kind", "task") == "task" and "spec" not in body:
        project = {"project": body["project"]} if "project" in body else {}
        spec = await post_spec(client, project, headers)
        if spec.status_code == 201:  # else the task create reports the same project error
            body["spec"] = spec.json()["key"]
    return await client.post(TASKS, json=body, headers=headers)


PLAN_BODY = valid_docs()[1]["body"]
