"""Tasks routes, mounted on both the web and the service app. Only the actor dependency
differs: a user on the web app, the forwarded agent identity on the service app."""

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from psycopg_pool import AsyncConnectionPool

from agents_taskboard.api.actors import DEFAULT_PROJECT, Actor
from agents_taskboard.api.errors import ApiError
from agents_taskboard.api.schemas import (
    CommentCreate,
    DepsPut,
    ListStatus,
    TaskCreate,
    TaskPatch,
)
from agents_taskboard.db import specs as specs_repo
from agents_taskboard.db import steps as steps_repo
from agents_taskboard.db import tasks as repo
from agents_taskboard.labels import normalize_labels
from agents_taskboard.projects import ProjectLookup
from agents_taskboard.settings import Settings

MAX_LIMIT = 200


def task_id_of(key: str) -> int:
    task_id = repo.parse_key(key)
    if task_id is None:
        raise ApiError(404, "not_found", f"no task {key}")
    return task_id


def pool_of(request: Request) -> AsyncConnectionPool:
    return request.app.state.pool


def public_url(request: Request) -> str:
    settings: Settings = request.app.state.settings
    return settings.public_base_url


async def load_one(
    request: Request, actor: Actor, task_id: int, window: repo.Window = repo.NO_WINDOW
) -> dict[str, Any]:
    """The full task JSON, or 404 (also outside the actor's projects)."""
    async with pool_of(request).connection() as conn:
        found = await repo.load_tasks(conn, actor, [task_id], public_url(request), window)
    if not found:
        raise ApiError(404, "not_found", f"no task T-{task_id}")
    return found[0]


async def require_target(request: Request, actor: Actor, project: str) -> None:
    """A create or move into `project`: 403 `project_forbidden` outside the actor's scope, 422
    when the orchestrator does not know it or it is archived. `default` always exists and
    cannot be archived, so it is not looked up."""
    if not actor.may_use(project):
        raise ApiError(403, "project_forbidden", f"project {project} is outside your projects")
    if project != DEFAULT_PROJECT:
        lookup: ProjectLookup = request.app.state.projects
        await lookup.require_active(project)


async def resolve_spec(request: Request, actor: Actor, key: str) -> tuple[int, str]:
    """(spec id, project) of a live spec in the actor's scope; 404 like an unknown key."""
    spec_id = specs_repo.parse_spec_key(key)
    async with pool_of(request).connection() as conn:
        spec = None if spec_id is None else await specs_repo.get_spec(conn, actor, spec_id)
    if spec_id is None or spec is None:
        raise ApiError(404, "not_found", f"no spec {key}")
    return spec_id, spec["project"]


def _mismatch(project: str, spec_project: str) -> None:
    if project != spec_project:
        raise ApiError(
            422, "project_mismatch", f"the spec is in project {spec_project}, not {project}"
        )


def _resolve_assignee(body: TaskCreate | TaskPatch, actor: Actor) -> tuple[bool, str | None]:
    """(set, session): whether the request names an assignee, and which one."""
    if body.assignee_self:
        if actor.session_id is None:
            raise ApiError(422, "invalid_request", "assignee_self needs an agent session")
        return True, actor.session_id
    return "assignee_session" in body.model_fields_set, body.assignee_session


def build_router(actor_dep: Callable[..., Actor]) -> APIRouter:  # noqa: C901, PLR0915
    router = APIRouter()
    ActorDep = Annotated[Actor, Depends(actor_dep)]

    @router.post("/tasks", status_code=201)
    async def create_task(
        body: TaskCreate, request: Request, response: Response, actor: ActorDep
    ) -> dict[str, Any]:
        _, assignee = _resolve_assignee(body, actor)
        spec_id = None
        if body.spec is not None:
            spec_id, spec_project = await resolve_spec(request, actor, body.spec)
            if body.project is not None:
                _mismatch(body.project, spec_project)
            project = spec_project
        else:
            project = body.project or actor.default_project()
        await require_target(request, actor, project)
        if spec_id is None:
            raise ApiError(
                422, "spec_required", "a task needs a spec: create the spec first, then the task"
            )
        new = repo.NewTask(
            title=body.title,
            body=body.body,
            kind=body.kind,
            status=body.status or ("idea" if body.kind == "idea" else "open"),
            labels=body.labels,
            assignee_session=assignee,
            client_key=body.client_key,
            project=project,
            spec_id=spec_id,
        )
        try:
            async with pool_of(request).connection() as conn:
                task_id, created = await repo.create_task(conn, actor, new)
        except repo.SpecMoved:
            raise ApiError(422, "project_mismatch", "the spec moved to another project") from None
        except repo.SpecGone:
            raise ApiError(404, "not_found", "the spec was deleted") from None
        if not created:
            response.status_code = 200
        return await load_one(request, actor, task_id)

    @router.get("/tasks")
    async def list_tasks(
        request: Request,
        actor: ActorDep,
        status: ListStatus = "active",
        project: str | None = None,
        session: str | None = None,
        mine: bool = False,
        waiting: bool = False,
        label: Annotated[list[str] | None, Query()] = None,
        spec: str | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        spec_id = None
        if spec is not None:
            spec_id = specs_repo.parse_spec_key(spec)
            if spec_id is None:
                raise ApiError(422, "invalid_request", "spec must be a key like S-1")
        if mine:
            if actor.session_id is None:
                raise ApiError(422, "invalid_request", "mine needs an agent session")
            if session is not None and session != actor.session_id:
                raise ApiError(422, "invalid_request", "mine conflicts with session")
            session = actor.session_id
        try:
            labels = normalize_labels(label) if label else None
        except ValueError as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        try:
            async with pool_of(request).connection() as conn:
                ids, next_cursor = await repo.list_task_ids(
                    conn,
                    actor,
                    project=project,
                    status=status,
                    session=session,
                    waiting=waiting,
                    labels=labels,
                    spec_id=spec_id,
                    limit=limit,
                    cursor=cursor,
                )
                items = await repo.load_tasks(conn, actor, ids, public_url(request))
        except repo.BadCursor as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        return {"items": items, "next_cursor": next_cursor}

    @router.get("/tasks/{key}")
    async def get_task(
        key: str,
        request: Request,
        actor: ActorDep,
        events_limit: Annotated[int | None, Query(ge=0, le=MAX_LIMIT)] = None,
        events_before: Annotated[int | None, Query(ge=1)] = None,
        comments_limit: Annotated[int | None, Query(ge=0, le=MAX_LIMIT)] = None,
        comments_before: Annotated[int | None, Query(ge=1)] = None,
    ) -> dict[str, Any]:
        window = repo.Window(events_limit, events_before, comments_limit, comments_before)
        return await load_one(request, actor, task_id_of(key), window)

    @router.patch("/tasks/{key}")
    async def patch_task(  # noqa: C901, PLR0912
        key: str, body: TaskPatch, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        task_id = task_id_of(key)
        changes: dict[str, Any] = {}
        for field in ("title", "body", "status", "labels", "project", "refs"):
            if field in body.model_fields_set:
                value = getattr(body, field)
                if value is None:
                    raise ApiError(422, "invalid_request", f"{field} cannot be null")
                changes[field] = value
        if body.refs is not None:
            changes["refs"] = [ref.model_dump() for ref in body.refs]
        if "model" in body.model_fields_set:
            changes["model"] = body.model
        is_set, assignee = _resolve_assignee(body, actor)
        if is_set:
            changes["assignee_session"] = assignee
        if "spec" in body.model_fields_set:
            if body.spec is None:
                raise ApiError(422, "spec_required", "a task cannot leave its spec")
            changes["spec_id"], spec_project = await resolve_spec(request, actor, body.spec)
            if "project" in changes:
                _mismatch(changes["project"], spec_project)
            changes["project"] = spec_project
        if not changes:
            raise ApiError(422, "invalid_request", "no fields to change")
        if "project" in changes:
            current = await load_one(request, actor, task_id)
            if changes["project"] != current["project"]:
                await require_target(request, actor, changes["project"])
        try:
            async with pool_of(request).connection() as conn:
                await repo.patch_task(conn, actor, task_id, body.version, changes)
        except repo.NotFound:
            raise ApiError(404, "not_found", f"no task {key}") from None
        except repo.StaleVersion:
            raise ApiError(412, "stale_version", "task changed since it was read") from None
        except repo.SpecMoved:
            raise ApiError(422, "project_mismatch", "the spec moved to another project") from None
        except repo.SpecRequired:
            raise ApiError(
                422,
                "spec_required",
                "a project move needs a new spec; a task needs a spec before it can be open"
                " or in progress",
            ) from None
        except repo.SpecGone:
            raise ApiError(404, "not_found", "the spec was deleted") from None
        except specs_repo.TooLarge as exc:
            raise ApiError(413, "payload_too_large", str(exc)) from None
        except specs_repo.InvalidRequest as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        return await load_one(request, actor, task_id)

    @router.put("/tasks/{key}/deps")
    async def set_deps(
        key: str, body: DepsPut, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        """Set one plan step's dependencies (task keys of steps of the same spec)."""
        task_id = task_id_of(key)
        depends_on = [repo.parse_key(dep) for dep in body.depends_on]
        if any(dep is None for dep in depends_on):
            raise ApiError(422, "invalid_request", "depends_on names task keys like T-1")
        try:
            async with pool_of(request).connection() as conn:
                await steps_repo.set_deps(
                    conn, actor, task_id, [dep for dep in depends_on if dep is not None]
                )
        except steps_repo.NotFound:
            raise ApiError(404, "not_found", f"no task {key}") from None
        except steps_repo.DependencyCycle:
            raise ApiError(422, "dependency_cycle", "the dependencies would form a cycle") from None
        except steps_repo.InvalidRequest as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        return await load_one(request, actor, task_id)

    @router.post("/tasks/{key}/comments", status_code=201)
    async def add_comment(
        key: str, body: CommentCreate, request: Request, actor: ActorDep
    ) -> dict[str, Any]:
        task_id = task_id_of(key)
        try:
            async with pool_of(request).connection() as conn:
                await repo.add_comment(conn, actor, task_id, body.body)
        except repo.NotFound:
            raise ApiError(404, "not_found", f"no task {key}") from None
        return await load_one(request, actor, task_id)

    return router
