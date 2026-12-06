"""The notifier: pushes each pending hook event to the orchestrator route (404: dropped), and
sends each pending notice to its session as a content-free chat message, except
an approval notice, which carries the verdict and the user's note. Each loop pass first expires
due approvals.

Delivery is at-least-once. The row lock (FOR UPDATE SKIP LOCKED) is held across the send and
mark_sent in one transaction, so a second notifier skips the row; a crash between the send and
the commit re-sends it after restart (a rare duplicate), and a pending row is never lost.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import httpx
import psycopg
from agents_common.db import listen, open_pool
from agents_common.orchestrator import (
    NotFound,
    OrchestratorClient,
    OrchestratorError,
    OrchestratorUnavailable,
)
from agents_common.runtime import advisory_singleton, run_service
from psycopg_pool import AsyncConnectionPool

from agents_taskboard.autostart import UsageSource, handle_new, run_queues
from agents_taskboard.db.decisions import approval_outcome, expire_approvals
from agents_taskboard.db.events import (
    CHANNEL,
    SPEC_CHANNEL,
    claim_external_events,
    claim_label_event,
    mark_scanned,
)
from agents_taskboard.db.hook_events import (
    claim_hook_event,
    mark_hook_event_sent,
    schedule_hook_event_retry,
)
from agents_taskboard.db.notices import (
    claim_notice,
    enqueue_label_notice,
    enqueue_linked_notice,
    mark_sent,
    schedule_retry,
)
from agents_taskboard.db.spec_starts import START_CHANNEL
from agents_taskboard.db.specs import spec_key
from agents_taskboard.db.tasks import task_key, task_url
from agents_taskboard.presets import PresetLookup
from agents_taskboard.settings import Settings
from agents_taskboard.usage import UsageClient

log = logging.getLogger(__name__)

LOCK_NAME = "agents-taskboard-notifier"
NOTE_CHARS = 300


def open_questions_text(count: int) -> str:
    """'no open questions', '1 open question' or 'N open questions'."""
    if count == 0:
        return "no open questions"
    return f"{count} open question{'' if count == 1 else 's'}"


def notice_text(key: str, public_url: str, open_count: int) -> str:
    """The whole message: a task key, its open question count and a link, never any content."""
    url = task_url(public_url.rstrip("/"), key)
    return f"Task {key} was updated ({open_questions_text(open_count)}): {url}"


def spec_notice_text(key: str, public_url: str, open_count: int) -> str:
    """The whole message about a spec: its key, its open question count and a link."""
    url = f"{public_url.rstrip('/')}/specs/{key}"
    return f"Spec {key} was updated ({open_questions_text(open_count)}): {url}"


_TASK_OPEN_QUESTIONS_SQL = (
    "SELECT count(*) FROM decisions WHERE task_id = %s AND status = 'open' AND kind = 'question'"
)
_SPEC_OPEN_QUESTIONS_SQL = (
    "SELECT count(*) FROM decisions d JOIN tasks t ON t.id = d.task_id"
    " WHERE t.spec_id = %s AND d.status = 'open' AND d.kind = 'question'"
)


async def count_open_questions(conn: psycopg.AsyncConnection, sql: str, id_: int) -> int:
    async with conn.cursor() as cur:
        await cur.execute(sql, (id_,))
        row = await cur.fetchone()
    return int(row[0]) if row else 0


def approval_notice_text(
    decision_id: int, key: str, status: str, answer: Any, note: str | None, public_url: str
) -> str:
    """An approval's outcome: GO or NO-GO by the user with the user's note (whitespace collapsed,
    cut to NOTE_CHARS), or EXPIRED, and a link to the task."""
    url = task_url(public_url.rstrip("/"), key)
    head = f"Approval D-{decision_id} ({key})"
    if status == "expired":
        return f"{head} EXPIRED - {url}"
    verdict = "GO" if answer["choice"] == 0 else "NO-GO"
    text = f"{head} {verdict} by the user"
    if note:
        note = " ".join(note.split())
        if len(note) > NOTE_CHARS:
            note = note[:NOTE_CHARS] + "..."
        text += f": {note}"
    return f"{text} - {url}"


class SessionLookup:
    """Live orchestrator sessions by label and project: `GET /api/v1/sessions?label=..`
    (repeatable, any match)`&project=..&superleaders=include` on the service port.
    agents-common's client has no such call and stays untouched.
    The response is a plain list (no paging)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 15,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def live_session_ids(self, labels: list[str], project: str) -> list[str]:
        """Ids of live sessions carrying any of `labels` that are in `project` or are
        superleaders; OrchestratorUnavailable on any failure, so the caller retries. A 422 (project
        unknown to the orchestrator) is not retryable: no sessions."""
        path = "/api/v1/sessions"
        try:
            resp = await self._http.get(
                path,
                params=[
                    *(("label", x) for x in labels),
                    ("project", project),
                    ("superleaders", "include"),
                ],
            )
        except httpx.HTTPError as exc:
            raise OrchestratorUnavailable(f"GET {path}: {exc!r}") from exc
        if resp.status_code == 422:
            log.warning("label lookup: project %r unknown to the orchestrator, no notices", project)
            return []
        if resp.status_code != 200:
            raise OrchestratorUnavailable(f"GET {path}: HTTP {resp.status_code}")
        wanted = set(labels)
        try:
            return [
                str(s["id"])
                for s in resp.json()
                if s.get("desired", "active") == "active" and wanted & set(s.get("labels") or [])
            ]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise OrchestratorUnavailable(f"GET {path}: malformed response: {exc!r}") from exc


class HookEventSender:
    """Pushes hook events to the orchestrator: `POST /internal/v1/hook-events` with the service
    token (same base URL as the session messages). agents-common's client has no such call."""

    PATH = "/internal/v1/hook-events"

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 15,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def send(self, body: dict[str, str | None]) -> bool:
        """True: delivered. False: the route is not deployed (404), a permanent drop.
        OrchestratorUnavailable on a connection error or any other status, so the caller
        retries."""
        try:
            resp = await self._http.post(self.PATH, json=body)
        except httpx.HTTPError as exc:
            raise OrchestratorUnavailable(f"POST {self.PATH}: {exc!r}") from exc
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            raise OrchestratorUnavailable(f"POST {self.PATH}: HTTP {resp.status_code}")
        return True


async def send_next_hook_event(
    pool: AsyncConnectionPool, sender: HookEventSender, backoff_base: float, backoff_max: float
) -> bool | None:
    """Push one due pending hook event. None: nothing due; True: ended (delivered, or dropped
    because the route answered 404); False: the send failed, the row stays pending on its own
    retry schedule."""
    async with pool.connection() as conn:
        event = await claim_hook_event(conn)
        if event is None:
            return None
        try:
            delivered = await sender.send(event.body())
        except OrchestratorUnavailable as exc:
            log.warning("hook event %s send failed, will retry: %s", event.id, exc)
            failed = event.id
        else:
            failed = None
            if not delivered:
                log.info("hook event %s dropped: route %s not deployed", event.id, sender.PATH)
            await mark_hook_event_sent(conn, event.id)
            return True
    async with pool.connection() as conn:
        await schedule_hook_event_retry(conn, failed, backoff_base, backoff_max)
    return False


async def scan_label_events(conn: psycopg.AsyncConnection, lookup: SessionLookup) -> bool | None:
    """Scan one unscanned `label_added` event: queue a label notice for every live session
    sharing an added label in the task's project (plus superleaders), except the session that
    made the change. None: nothing to scan.
    A failed lookup raises and, with the caller's transaction rolled back, leaves the event
    unscanned (no loss; the unique index makes a re-scan duplicate-free)."""
    event = await claim_label_event(conn)
    if event is None:
        return None
    for session_id in await lookup.live_session_ids(event.labels, event.project):
        if session_id != event.actor_session:
            await enqueue_label_notice(conn, event.task_id, session_id)
    await mark_scanned(conn, event.id)
    return True


async def scan_external_events(conn: psycopg.AsyncConnection, lookup: SessionLookup) -> bool | None:
    """Scan one unscanned `external_change` event: queue a linked notice for the task's live
    assignee session and every live session of the task's label audience (labels, project and
    superleaders), except the session that made the change. None: nothing to scan.
    A failed lookup raises and leaves the event unscanned, as in `scan_label_events`."""
    event = await claim_external_events(conn)
    if event is None:
        return None
    audience: set[str] = set()
    if event.labels:
        audience.update(await lookup.live_session_ids(event.labels, event.project))
    if event.assignee_session:
        audience.add(event.assignee_session)
    audience.discard(event.actor_session or "")
    for session_id in sorted(audience):
        await enqueue_linked_notice(conn, event.task_id, session_id)
    await mark_scanned(conn, event.id)
    return True


async def send_next(
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    public_url: str,
    backoff_base: float,
    backoff_max: float,
) -> bool | None:
    """Send one due pending notice. None: nothing due; True: ended (sent, or the session is
    gone); False: the send failed, the row stays pending on its own retry schedule so later
    notices are not held up."""
    async with pool.connection() as conn:
        notice = await claim_notice(conn)
        if notice is None:
            return None
        if notice.reason == "approval":
            outcome = (
                await approval_outcome(conn, notice.decision_id)
                if notice.decision_id is not None
                else None
            )
            if outcome is None:
                await mark_sent(conn, notice.id)
                return True
            task_id, status, answer, note = outcome
            text = approval_notice_text(
                notice.decision_id, task_key(task_id), status, answer, note, public_url
            )
        elif notice.spec_id is not None:
            count = await count_open_questions(conn, _SPEC_OPEN_QUESTIONS_SQL, notice.spec_id)
            text = spec_notice_text(spec_key(notice.spec_id), public_url, count)
        else:
            assert notice.task_id is not None
            count = await count_open_questions(conn, _TASK_OPEN_QUESTIONS_SQL, notice.task_id)
            text = notice_text(task_key(notice.task_id), public_url, count)
        failed = None
        try:
            await client.post_message(notice.session_id, text)
        except NotFound:
            log.info("notice %s: session %s is gone; ended", notice.id, notice.session_id)
        except (OrchestratorError, OrchestratorUnavailable) as exc:
            log.warning("notice %s send failed, will retry: %s", notice.id, exc)
            failed = notice.id
        if failed is None:
            await mark_sent(conn, notice.id)
            return True
    # the send transaction ended without changing the row; reschedule it in a separate one
    async with pool.connection() as conn:
        await schedule_retry(conn, failed, backoff_base, backoff_max)
    return False


async def _wake_on_notify(url: str, channel: str, wake: asyncio.Event) -> None:
    async for _ in listen(url, channel):
        wake.set()


async def _sleep(seconds: float, wake: asyncio.Event, stop: asyncio.Event) -> None:
    waits = [asyncio.create_task(e.wait()) for e in (wake, stop)]
    try:
        await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()


async def _expire(pool: AsyncConnectionPool) -> int:
    """Expire due approvals; a db error (e.g. a deadlock victim) is retried on the next pass."""
    try:
        async with pool.connection() as conn:
            return await expire_approvals(conn)
    except psycopg.Error as exc:
        log.warning("approval expiry sweep failed, retrying next pass: %s", exc)
        return 0


class _ScanBackoff:
    """Pauses label scanning (never sending), capped exponential backoff after a failed lookup."""

    def __init__(self, settings: Settings) -> None:
        self._base = settings.notifier_poll_seconds
        self._max = settings.notifier_backoff_max_seconds
        self._failures = 0
        self._resume = 0.0

    def remaining(self, now: float) -> float:
        return self._resume - now

    async def scan(self, pool: AsyncConnectionPool, lookup: SessionLookup, now: float):
        """The scan result (None when paused; the label result alone when the external scan
        failed, None when the label scan failed)."""
        if now < self._resume:
            return None
        scanned = None
        try:
            async with pool.connection() as conn:
                scanned = await scan_label_events(conn, lookup)
            async with pool.connection() as conn:
                external = await scan_external_events(conn, lookup)
        except (OrchestratorError, OrchestratorUnavailable) as exc:
            delay = min(self._base * 2**self._failures, self._max)
            self._failures = min(self._failures + 1, 30)
            self._resume = now + delay
            log.warning("label scan failed, retrying in %.1fs: %s", delay, exc)
            return scanned
        self._failures = 0
        return scanned or external


async def _deliver(
    settings: Settings,
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    hooks: HookEventSender,
    usage: UsageSource | None,
    presets: PresetLookup,
) -> tuple[bool, bool]:
    """One sending pass: notices, hook events, new spec starts, start queues. Returns (a
    notice, hook event or start get handled, queues did work)."""
    result = await send_next(
        pool,
        client,
        settings.public_base_url,
        settings.notifier_poll_seconds,
        settings.notifier_backoff_max_seconds,
    )
    hooked = await send_next_hook_event(
        pool,
        hooks,
        settings.notifier_poll_seconds,
        settings.notifier_backoff_max_seconds,
    )
    started = await handle_new(
        pool,
        client,
        settings.public_base_url,
        settings.notifier_poll_seconds,
        settings.notifier_backoff_max_seconds,
    )
    queued = await run_queues(
        pool,
        client,
        usage,
        presets,
        settings.public_base_url,
        settings.notifier_poll_seconds,
        settings.notifier_backoff_max_seconds,
    )
    handled = result is not None or hooked is not None or started is not None
    return handled, bool(queued)


def _defaults(
    settings: Settings,
    client: OrchestratorClient,
    lookup: SessionLookup | None,
    hooks: HookEventSender | None,
    presets: PresetLookup | None,
) -> tuple[SessionLookup, HookEventSender, PresetLookup]:
    """Fill the collaborators the caller did not inject."""
    token = settings.orchestrator_token.get_secret_value()
    return (
        SessionLookup(settings.orchestrator_url, token) if lookup is None else lookup,
        HookEventSender(settings.orchestrator_url, token) if hooks is None else hooks,
        PresetLookup(client) if presets is None else presets,
    )


async def run_notifier(
    settings: Settings,
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    stop: asyncio.Event,
    lookup: SessionLookup | None = None,
    usage: UsageSource | None = None,
    presets: PresetLookup | None = None,
    hooks: HookEventSender | None = None,
) -> None:
    """Expire due approvals, then scan label events, then drain due notices, then handle new spec
    starts, then run the spec start queues (`usage` None: the gate reads usage_unknown and nothing
    starts; `presets` defaults to a lookup over `client`), then wait for NOTIFY task_changed,
    spec_changed or spec_start or the poll interval. A failed send only reschedules its own row
    (exponential, capped), so it never stalls other notices; a failed label lookup leaves its event
    unscanned and pauses only the scanning (same backoff), never the sending. Runs until `stop` is
    set."""
    own = lookup is None
    own_hooks = hooks is None
    lookup, hooks, presets = _defaults(settings, client, lookup, hooks, presets)
    wake = asyncio.Event()
    backoff = _ScanBackoff(settings)
    loop = asyncio.get_running_loop()
    url = settings.database_url.get_secret_value()
    listeners = [
        asyncio.create_task(_wake_on_notify(url, channel, wake))
        for channel in (CHANNEL, SPEC_CHANNEL, START_CHANNEL)
    ]
    try:
        while not stop.is_set():
            wake.clear()
            expired = await _expire(pool)
            scanned = await backoff.scan(pool, lookup, loop.time())
            handled, queued = await _deliver(settings, pool, client, hooks, usage, presets)
            idle = not handled and scanned is None
            if idle and not queued and not expired:
                wait = settings.notifier_poll_seconds
                if backoff.remaining(loop.time()) > 0:
                    wait = min(wait, backoff.remaining(loop.time()))
                await _sleep(wait, wake, stop)
    finally:
        if own:
            await lookup.aclose()
        if own_hooks:
            await hooks.aclose()
        for listener in listeners:
            listener.cancel()
        for listener in listeners:
            with contextlib.suppress(asyncio.CancelledError):
                await listener


async def run_singleton(
    settings: Settings,
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    stop: asyncio.Event,
    lookup: SessionLookup | None = None,
    usage: UsageSource | None = None,
    presets: PresetLookup | None = None,
) -> None:
    """One notifier cluster-wide: wait for the advisory lock, then run."""
    async with advisory_singleton(pool, LOCK_NAME):
        await run_notifier(settings, pool, client, stop, lookup, usage, presets)


async def serve(settings: Settings, stop: asyncio.Event) -> None:
    """The `taskboard notifier` process body."""
    pool = await open_pool(settings.database_url.get_secret_value(), min_size=2, max_size=4)
    client = OrchestratorClient(
        settings.orchestrator_url, settings.orchestrator_token.get_secret_value()
    )
    usage = None
    if settings.usage_url:
        usage = UsageClient(
            settings.usage_url,
            settings.usage_token.get_secret_value(),
            cache_seconds=settings.usage_cache_seconds,
        )
    try:
        await run_singleton(settings, pool, client, stop, usage=usage, presets=PresetLookup(client))
    finally:
        if usage is not None:
            await usage.aclose()
        await client.aclose()
        await pool.close()


def main(settings: Settings) -> int:
    """Run the notifier until SIGTERM or SIGINT; the exit code."""
    logging.basicConfig(level=settings.log_level.upper(), force=True)
    return asyncio.run(
        run_service(
            lambda stop: serve(settings, stop), grace_seconds=settings.shutdown_grace_seconds
        )
    )
