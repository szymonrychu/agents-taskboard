"""Per-project autostart limits (S-51). No defaults: an absent row or a NULL value means the
project's autostart is off."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import psycopg
from agents_common.db.pool import notify

from agents_taskboard.api.actors import Actor
from agents_taskboard.db.scope import scoped
from agents_taskboard.db.spec_starts import START_CHANNEL


@dataclass(frozen=True)
class AutostartSettings:
    project: str
    max_active_sessions: int | None
    max_usage_pct: int | None
    updated_at: datetime | None
    enabled: bool = False
    preset_id: str | None = None

    @property
    def configured(self) -> bool:
        return self.max_active_sessions is not None and self.max_usage_pct is not None

    @property
    def on(self) -> bool:
        """Autostart runs only while switched on and both limits are set."""
        return self.enabled and self.configured


_COLUMNS = "project, max_active_sessions, max_usage_pct, updated_at, enabled, preset_id"


async def settings_for(
    conn: psycopg.AsyncConnection, projects: list[str]
) -> dict[str, AutostartSettings]:
    """The settings of each named project; a project without a row gets unset values."""
    cur = await conn.execute(
        f"SELECT {_COLUMNS} FROM project_settings WHERE project = ANY(%s)", (projects,)
    )
    found = {row[0]: AutostartSettings(*row) for row in await cur.fetchall()}
    return {p: found.get(p) or AutostartSettings(p, None, None, None) for p in projects}


async def list_settings(
    conn: psycopg.AsyncConnection, actor: Actor, project: str | None
) -> list[AutostartSettings]:
    """The settings rows in the actor's projects (optionally one project), by project."""
    scope, params = scoped(actor, "project")
    where = " AND project = %s" if project is not None else ""
    if project is not None:
        params = [*params, project]
    cur = await conn.execute(
        f"SELECT {_COLUMNS} FROM project_settings WHERE true{scope}{where} ORDER BY project",
        params,
    )
    return [AutostartSettings(*row) for row in await cur.fetchall()]


async def get_settings(conn: psycopg.AsyncConnection, project: str) -> AutostartSettings:
    return (await settings_for(conn, [project]))[project]


_PATCHABLE = ("enabled", "max_active_sessions", "max_usage_pct", "preset_id")


async def patch_settings(
    conn: psycopg.AsyncConnection,
    project: str,
    changes: dict[str, bool | int | str | None],
    updated_by: str | None = None,
) -> AutostartSettings:
    """Upsert only the given fields (omitted keeps the stored value; a new row starts from NULL
    limits, no preset and `enabled` false) and wake the notifier (payload: the project)."""
    fields = [name for name in _PATCHABLE if name in changes]
    names = ", ".join(["project", *fields, "updated_by"])
    marks = ", ".join(["%s"] * (len(fields) + 2))
    sets = "".join(f"{name} = EXCLUDED.{name}, " for name in fields)
    cur = await conn.execute(
        f"INSERT INTO project_settings ({names}) VALUES ({marks})"
        f" ON CONFLICT (project) DO UPDATE SET {sets}updated_by = EXCLUDED.updated_by,"
        f" updated_at = now() RETURNING {_COLUMNS}",
        (project, *(changes[name] for name in fields), updated_by),
    )
    await notify(conn, START_CHANNEL, project)
    return AutostartSettings(*(await cur.fetchone()))
