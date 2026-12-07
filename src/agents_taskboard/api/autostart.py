"""Spec autostart routes (S-51): the per-project start queue with its state, move and remove of a
queued start, and the project's autostart limits.

The queue routes sit under `/specs` (so the orchestrator spec relay covers them) and are mounted
on every listener before the spec router, else `/specs/{key}` would capture `/specs/queue`. Remove
and the settings routes are user routes (web and delegate listeners). A move belongs to the user
and a superleader.
"""

from collections.abc import Callable
from typing import Annotated, Any

import psycopg
from agents_common.orchestrator import OrchestratorError, OrchestratorUnavailable
from fastapi import APIRouter, Depends, Request, Response

from agents_taskboard.api.actors import DEFAULT_PROJECT, Actor
from agents_taskboard.api.errors import ApiError
from agents_taskboard.api.schemas import (
    AutostartPatch,
    AutostartPut,
    AutostartView,
    ProjectQueue,
    QueueMove,
    SpecQueue,
)
from agents_taskboard.api.specs import require_user_or_superleader
from agents_taskboard.api.tasks import pool_of
from agents_taskboard.db import project_settings as settings_repo
from agents_taskboard.db import spec_starts as repo
from agents_taskboard.db.events import append_spec_event, notify_spec_changed
from agents_taskboard.db.spec_starts import HOLD_REASONS


async def project_queues(
    conn: psycopg.AsyncConnection, actor: Actor, project: str | None
) -> list[dict[str, Any]]:
    """One entry per project in scope that has queued starts or a settings row. The state is
    `off` unless enabled with both limits set, `idle` with an empty queue, else the head's hold
    or `ready`."""
    rows = await repo.list_queue(conn, actor, project)
    settings = {s.project: s for s in await settings_repo.list_settings(conn, actor, project)}
    items: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        items.setdefault(row["project"], []).append(
            {
                "id": row["id"],
                "spec": row["spec"],
                "title": row["title"],
                "position": row["rank"],
                "ordinal": row["ordinal"],
                "hold_reason": row["hold_reason"],
                "created_at": row["created_at"],
            }
        )
    out = []
    for name in sorted(items.keys() | settings.keys()):
        found = settings.get(name)
        queue = items.get(name, [])
        if found is None or not found.on:
            state = "off"
        elif not queue:
            state = "idle"
        else:
            # a hold stored before the project was configured (autostart_off) is stale: ready
            hold = queue[0]["hold_reason"]
            state = hold if hold in HOLD_REASONS and hold != "autostart_off" else "ready"
        out.append(
            {
                "project": name,
                "max_active_sessions": found.max_active_sessions if found else None,
                "max_usage_pct": found.max_usage_pct if found else None,
                "enabled": found.enabled if found else False,
                "preset_id": found.preset_id if found else None,
                "state": state,
                "items": queue,
            }
        )
    return out


def updated_by_of(actor: Actor) -> str:
    return f"agent:{actor.session_id}" if actor.kind == "agent" else f"user:{actor.via}"


def settings_view(found: settings_repo.AutostartSettings) -> dict[str, Any]:
    return {
        "project": found.project,
        "max_active_sessions": found.max_active_sessions,
        "max_usage_pct": found.max_usage_pct,
        "enabled": found.enabled,
        "preset_id": found.preset_id,
        "configured": found.configured,
        "updated_at": found.updated_at,
    }


async def require_valid_preset(request: Request, preset_id: str, actor: Actor) -> None:
    """The default preset must exist for every actor; a superleader may only choose presets the
    user marked superleader_manageable (the orchestrator refuses it session creation from any
    other, decision 388) and the taskboard starts sessions with service credentials, so it checks
    the same at the choice."""
    try:
        preset = await request.app.state.presets.get(preset_id)
    except (OrchestratorError, OrchestratorUnavailable):
        raise ApiError(
            503, "upstream_unavailable", "the orchestrator cannot validate the preset"
        ) from None
    if preset is None:
        raise ApiError(404, "preset_not_found", "the orchestrator does not know the preset")
    if actor.is_superleader and not preset.superleader_manageable:
        raise ApiError(403, "not_manageable", "the preset is not manageable by a superleader")


def _add_queue_routes(router: APIRouter, actor_dep: Callable[..., Actor]) -> None:
    ActorDep = Annotated[Actor, Depends(actor_dep)]

    @router.get("/specs/queue", response_model=SpecQueue)
    async def get_queue(
        request: Request, actor: ActorDep, project: str | None = None
    ) -> dict[str, Any]:
        async with pool_of(request).connection() as conn:
            return {"projects": await project_queues(conn, actor, project)}

    @router.patch("/specs/queue/limits", response_model=ProjectQueue)
    async def patch_limits(
        body: AutostartPatch, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        require_user_or_superleader(actor, "changes the autostart limits")
        if body.project != DEFAULT_PROJECT:
            await request.app.state.projects.require_active(body.project)
        changes = body.model_dump(exclude_unset=True, exclude={"project"})
        if changes.get("preset_id") is not None:
            await require_valid_preset(request, changes["preset_id"], actor)
        async with pool_of(request).connection() as conn:
            await settings_repo.patch_settings(conn, body.project, changes, updated_by_of(actor))
            (queue,) = await project_queues(conn, actor, body.project)
        return queue


def _add_move_route(router: APIRouter, actor_dep: Callable[..., Actor]) -> None:
    ActorDep = Annotated[Actor, Depends(actor_dep)]

    @router.post("/specs/queue/{start_id}/move", response_model=ProjectQueue)
    async def move_start(
        start_id: int, body: QueueMove, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        require_user_or_superleader(actor, "reorders the spec queue")
        async with pool_of(request).connection() as conn:
            found = await repo.get_scoped(conn, actor, start_id)
            if found is None:
                raise ApiError(404, "not_found", f"no queued start {start_id}")
            spec_id, project = found
            try:
                # a 1-based rank is what the repository's position already means: it orders the
                # queued ids (gaps in the stored positions do not matter) and rewrites them densely
                await repo.move(conn, start_id, position=body.position, before=body.before)
            except repo.NotQueued:
                raise ApiError(409, "not_queued", "the start is not in the queue") from None
            except repo.InvalidMove as exc:
                raise ApiError(422, "invalid_request", str(exc)) from None
            (queue,) = await project_queues(conn, actor, project)
            rank = next(i["position"] for i in queue["items"] if i["id"] == start_id)
            await append_spec_event(
                conn,
                spec_id,
                actor,
                "implementation_queue_moved",
                {"start_id": start_id, "position": rank},
            )
            await notify_spec_changed(conn, spec_id)
        return queue


def _add_user_routes(router: APIRouter, actor_dep: Callable[..., Actor]) -> None:
    ActorDep = Annotated[Actor, Depends(actor_dep)]

    @router.delete("/specs/queue/{start_id}", status_code=204)
    async def remove_start(start_id: int, request: Request, actor: ActorDep) -> Response:
        async with pool_of(request).connection() as conn:
            if await repo.get_scoped(conn, actor, start_id) is None:
                raise ApiError(404, "not_found", f"no queued start {start_id}")
            try:
                spec_id = await repo.remove(conn, start_id)
            except repo.NotQueued:
                raise ApiError(409, "not_queued", "the start is not in the queue") from None
            await append_spec_event(
                conn, spec_id, actor, "implementation_trigger_removed", {"start_id": start_id}
            )
            await notify_spec_changed(conn, spec_id)
        return Response(status_code=204)

    @router.get("/projects/{slug}/autostart", response_model=AutostartView)
    # actor_dep is the auth gate for the route, the value itself is unused
    async def get_autostart(slug: str, request: Request, actor: ActorDep) -> dict[str, Any]:
        async with pool_of(request).connection() as conn:
            return settings_view(await settings_repo.get_settings(conn, slug))

    @router.put("/projects/{slug}/autostart", response_model=AutostartView)
    # the actor is recorded as updated_by
    async def put_autostart(
        slug: str, body: AutostartPut, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        if slug != DEFAULT_PROJECT:
            await request.app.state.projects.require_active(slug)
        changes: dict[str, bool | int | str | None] = {
            "max_active_sessions": body.max_active_sessions,
            "max_usage_pct": body.max_usage_pct,
        }
        if body.enabled is not None:
            changes["enabled"] = body.enabled
        if "preset_id" in body.model_fields_set:
            changes["preset_id"] = body.preset_id
        async with pool_of(request).connection() as conn:
            saved = await settings_repo.patch_settings(conn, slug, changes, updated_by_of(actor))
        return settings_view(saved)


def build_autostart_router(actor_dep: Callable[..., Actor], *, user_routes: bool) -> APIRouter:
    router = APIRouter()
    _add_queue_routes(router, actor_dep)
    _add_move_route(router, actor_dep)
    if user_routes:
        _add_user_routes(router, actor_dep)
    return router
