# agents-taskboard

Part of the workdir project (python).

## What this is

A Python microservice with its own Postgres database that keeps tasks and ideas for users and agents: description, labels, assignee session, comments, todo items, decisions (a question with options that the user answers), a history of every change, and notices that wake the sessions concerned. The user works in agents-web (`/tasks`); agents reach it through the orchestrator relay.

## Development

Run from this directory with mise:

- `mise run test:critical` - the critical fast lane (`pytest -m critical`)
- `mise run test` - tests (the database tests start Postgres 18 through testcontainers and need Docker)
- `mise run lint` - ruff check and format check
- `mise run fmt` - ruff format
- `mise run lint:chart` - `helm lint` of the chart

## Commands

The `taskboard` entry point (`uv run taskboard <command>`):

- `taskboard migrate` - apply the schema migrations to the service's own database and exit.
- `taskboard serve-web` - serve the user-facing api on `TASKBOARD_HTTP_PORT` (source allowlist, answer routes, SSE stream).
- `taskboard serve-service` - serve the relay api on `TASKBOARD_SERVICE_PORT` (bearer token, agent identity from forwarded headers, no answer routes, no stream).
- `taskboard serve-delegate` - serve the delegate listener on `TASKBOARD_DELEGATE_PORT` (cluster-only, bearer token list, acts as a user; exits 78 naming `TASKBOARD_DELEGATE_TOKENS` when the list is empty).
- `taskboard notifier` - send pending notices to their sessions; one instance sends at a time (advisory lock).

## Configuration

Every process reads one validated `TASKBOARD_*` environment. A bad or missing variable makes the process exit with code 78 and one line per variable. Secrets are never logged.

| Variable | Default | Meaning |
|---|---|---|
| `TASKBOARD_DATABASE_URL` | required | Postgres DSN of the service's own database |
| `TASKBOARD_ORCHESTRATOR_URL` | required | orchestrator service port the notifier messages sessions through and the listeners validate projects against (`GET /api/v1/projects/{slug}`) |
| `TASKBOARD_ORCHESTRATOR_TOKEN` | - | orchestrator service token; exactly one of this and the `_FILE` variable is required |
| `TASKBOARD_ORCHESTRATOR_TOKEN_FILE` | - | path of a file holding the token |
| `TASKBOARD_PUBLIC_BASE_URL` | required | absolute http(s) base of the task links in notices |
| `TASKBOARD_RELAY_TOKEN` | required | bearer token of the service listener (the orchestrator relay sends it) |
| `TASKBOARD_DELEGATE_TOKENS` | empty | comma-separated bearer tokens of the delegate listener; each must differ from `TASKBOARD_RELAY_TOKEN`; `serve-delegate` refuses to start with none |
| `TASKBOARD_MINDMAP_TOKENS` | empty | comma-separated bearer tokens of the mindmap caller (agents-mindmap); open only `POST /tasks/{key}/external-changes` on the delegate listener; each must differ from the relay and every delegate token |
| `TASKBOARD_DELEGATE_PORT` | `8003` | delegate listener port (1..65535, different from the web and service ports) |
| `TASKBOARD_ALLOWED_CIDRS` | `127.0.0.1/32` | comma-separated CIDRs allowed on the web listener (the oauth2-proxy sidecar or a port-forward) |
| `TASKBOARD_HTTP_HOST` | `0.0.0.0` | bind address of both listeners |
| `TASKBOARD_HTTP_PORT` | `8000` | web listener port |
| `TASKBOARD_SERVICE_PORT` | `8001` | service listener port (the chart sets 8002) |
| `TASKBOARD_NOTIFIER_POLL_SECONDS` | `5` | notifier poll interval and base retry delay |
| `TASKBOARD_NOTIFIER_BACKOFF_MAX_SECONDS` | `60` | cap of the per-notice retry delay |
| `TASKBOARD_USAGE_URL` | empty | absolute http(s) base of agents-usage (`GET /usage/v1/current`) for the autostart usage gate; empty means no source and every gate reads usage_unknown; an absent five_hour window means no 5-hour limit (only seven_day gates), an absent seven_day reads usage_unknown; needs `TASKBOARD_USAGE_TOKEN` |
| `TASKBOARD_USAGE_TOKEN` | empty | bearer token for agents-usage; required when the URL is set; the chart passes it to the notifier only |
| `TASKBOARD_USAGE_CACHE_SECONDS` | `30` | how long a usage answer, or a failure, is cached |
| `TASKBOARD_APPROVAL_MAX_TTL_SECONDS` | `604800` | largest `expires_in_seconds` an approval may ask (min 60); the default expiry of an approval is 72 hours, capped to this |
| `TASKBOARD_LOG_LEVEL` | `INFO` | log level |
| `TASKBOARD_SHUTDOWN_GRACE_SECONDS` | `20` | graceful shutdown wait |

## API

Base path `/taskboard/api/v1`. JSON in and out. The web listener refuses any socket peer outside `TASKBOARD_ALLOWED_CIDRS` with `403 forbidden` (forwarding headers are never read); the service listener answers `401 unauthorized` unless `Authorization: Bearer <relay token>` matches and takes the acting agent from the `X-Orch-Session` (required, `400 actor_required`), `X-Orch-Slug` and `X-Orch-Projects` (required, `*` or a comma list of 1..10 distinct project slugs whose first is the home project, `400 actor_required` when missing or malformed) headers. `GET /healthz` and `GET /readyz` (`503 not_ready` when the database is unreachable) are outside the base path and exempt from both gates. The service listener serves every route below except the answer routes and the stream. The delegate listener serves exactly the routes of the web listener (including the answer routes and the stream) as the user actor, behind `Authorization: Bearer <delegate token>` (`401 unauthorized` otherwise; the relay token does not open it); it has no ingress path and no oauth2 admission, and ask and withdraw still refuse a user (`403 agent_required`). `agents-app-connector` is its client. Its error statuses follow `openapi.json` except `401` replaces `403 forbidden`. The machine-readable contract of the web listener is `openapi.json`, regenerated with `uv run python -m agents_taskboard.api.openapi > openapi.json`; a test fails when it drifts from the app or when a route is missing from this section.

External changes (delegate listener only; not on the web or service listeners): `POST /taskboard/api/v1/tasks/{key}/external-changes` with `{"source": "mindmap", "ref": "M-<n>", "actor_session": "<uuid>" | null}` (strict: `ref` matches `^M-[1-9][0-9]*$`, no other field) tells the taskboard that something linked to the task changed in another service. `202 {"status": "accepted"}`; `404 not_found` for an unknown task; `422 invalid_request` for a bad body. It takes a mindmap token (`TASKBOARD_MINDMAP_TOKENS`) only: a delegate token gets `403 forbidden_token`, no or a wrong token `401 unauthorized`, and a mindmap token is `401` on every other delegate path. It logs an `external_change` event (detail `source` and `ref` only); the notifier then queues one `linked` notice (text unchanged: task key and link) for the task's assignee session and every live session of the task's label audience (its labels in its project, plus superleaders), except `actor_session`. A `linked` notice already pending for the same task and session absorbs the next one.

Projects: every task belongs to one project (a slug owned by the orchestrator; existing tasks are in `default`). The relay's `X-Orch-Projects` is the agent's scope: `*` is every project, a comma list of slugs (first = home project, where a create without `project` lands) only those projects. Web and delegate callers see every project. A task, todo item or decision outside the scope answers `404 not_found` with the same body as an unknown key; lists and cursors only ever return tasks of the scope; a create or move into a project outside the scope is `403 project_forbidden`. A create or move into a project other than `default` is validated against the orchestrator: `422 unknown_project`, `422 project_archived`, `503 upstream_unavailable` when it cannot answer (an active project is cached for 60 s).

Task keys look like `T-5`. Statuses: `idea`, `open`, `in_progress`, `done`, `dropped`; kinds: `idea`, `task`. A task carries a `version`; `PATCH` needs it and answers `412 stale_version` when the task changed. Labels are normalised (trimmed, lowercase, `[a-z0-9-_.:]`, at most 40 characters, at most 20).

### `GET /taskboard/api/v1/tasks`

List tasks. Query: `status` (`active` default, `done`, `dropped`, `all`), `project`, `spec` (tasks linked to that spec, `422` for a malformed key), `session`, `mine` (service listener, the acting session), `waiting` (only tasks with an open decision), `label` (repeatable, any match), `limit` (1..200, default 50), `cursor`. Returns `{"items": [...], "next_cursor": "..."|null}`.

### `POST /taskboard/api/v1/tasks`

Create an idea or task: `title`, `body`, `kind`, `status`, `labels`, `assignee_session` or `assignee_self` (agents), `client_key`, `project` (default: the agent's one project; `default` for a `*` agent and users), `spec` (a key `S-n`: the task takes the spec's project; an explicit other `project` is `422 project_mismatch`; a spec outside the scope or deleted is `404 not_found`). A `kind: task` needs a `spec` (`422 spec_required` otherwise, on every listener); `kind: idea` does not. `201` with the task; a repeated `client_key` of the same creator answers `200` with the existing task.

### `GET /taskboard/api/v1/tasks/{key}`

One task with its labels, linked spec key (`spec`, or null), plan fields (`step` number or null, `refs`, `model`, `depends_on` task keys), comments, todo, decisions and history. `404 not_found` for an unknown or malformed key. Optional `events_limit` and `comments_limit` (0..200) return only the newest N events or comments (oldest first); `events_before` and `comments_before` (ids) page back to items with a smaller id. Every task carries `events_total` and `comments_total`. `422 invalid_request` for out-of-range values.

### `PATCH /taskboard/api/v1/tasks/{key}`

Change `title`, `body`, `status`, `labels`, `project` (a move, logged as `project_changed`; it detaches the task from its spec), `spec` (`S-n` links the task and moves it into the spec's project, `null` unlinks; logged as `spec_set`; `422 project_mismatch` with a different `project`), `assignee_session` or `assignee_self`, `refs` (what implements a plan step: `[{kind: pr | commit | branch | tag | url, value}]`, at most 20) and `model` (`haiku`, `sonnet`, `opus`, `fable`, or null); `version` is required. The body of a plan step is capped at 32 KiB (`413 payload_too_large`); a step leaving its spec (`spec` or `project` change) loses its number and the spec's other steps are renumbered densely, bumping `steps_version`. `412 stale_version` when the task changed, `422 invalid_request` when nothing changes.

### `PUT /taskboard/api/v1/tasks/{key}/deps`

Set one plan step's dependencies: `depends_on` (task keys of steps of the same spec); a change bumps the spec's `steps_version`. `200` with the task. `422 dependency_cycle` when the dependencies would form a cycle (also a step depending on itself), `422 invalid_request` when the task or a dependency is not a step of that spec.

### `POST /taskboard/api/v1/tasks/{key}/comments`

Add a comment (`body`). `201`.

### `PUT /taskboard/api/v1/tasks/{key}/todo`

Replace the todo list (`items`: `text` and `status` `todo`, `inprogress` or `done`; at most 100).

### `PATCH /taskboard/api/v1/tasks/{key}/todo/{item_id}`

Change one todo item (`text`, `status`). `404 not_found` for an unknown item.

### `POST /taskboard/api/v1/tasks/{key}/decisions`

Ask a decision (agents only, `403 agent_required` for a user): `question`, `context`, `options` (2..8, each with `label`, `description`, `recommended`), `client_key` (a key the session already used for an approval is `409 client_key_conflict`). `201`, `200` on a replay. Optional `answered` (`answer`, `answer_ref` 1..200, `note`) records a question the user already answered in chat: the decision is stored answered with `answered_via` `chat` (an `answer` equal to an option label stores that choice, anything else stores free text), a `decision_answered` event, no notice for the asking session and no spec auto-approve; it never blocks the spec.

### `POST /taskboard/api/v1/tasks/{key}/approvals`

Ask a Go/No-go approval (agents only, `403 agent_required` for a user): `title` (the question, 1..200), `context`, `subject` (what is approved, 1..2000), `expires_in_seconds` (60..`TASKBOARD_APPROVAL_MAX_TTL_SECONDS`, default 72 hours capped to that; above the cap `422 invalid_request`), `client_key` (a replay by the same session on the task returns the existing approval; a key the session already used for a question decision is `409 client_key_conflict`). The options are fixed: `Go` (recommended) and `No-go`. `201`, `200` on a replay. Optional `answered` (`verdict` `go` or `no_go`, `answer_ref` 1..200, `note`) records an approval the user already answered in chat: stored answered with `answered_via` `chat`, no approval notice, never listed under `status=open`. The decision JSON of every decision carries `kind` (`question` or `approval`), `subject`, `expires_at`, `answered_via` and `answer_ref` (null for a question). `404 not_found` for an unknown task.

### `POST /taskboard/api/v1/tasks/{key}/decisions/{decision_id}/withdraw`

Withdraw an open decision (the asking session, or any superleader, i.e. an agent whose `X-Orch-Projects` is `*`; `403 forbidden` otherwise). Body required: `reason` (1..2000 characters, not blank) and exactly one of `superseded_by` (id of another existing decision in the caller's project scope, not the decision itself) or `answered_elsewhere` (free text, 1..4000, not blank); anything else is `422`. The decision JSON then carries `withdraw_reason`, `superseded_by`, `superseded_by_task_key` and `answered_elsewhere` (all null while open, answered, or withdrawn before migration 0003). `409 not_open` when it is no longer open.

### `POST /taskboard/api/v1/tasks/{key}/decisions/{decision_id}/answer`

Answer an open decision as the user: `choice` (option index) or `text`, plus an optional `note`. Web and delegate listeners only. An approval takes `choice` 0 (Go) or 1 (No-go) only; `text` is `422 invalid_request`. The decision records `answered_via` (`web` or `delegate`, the listener). `409 expired` when an approval has expired (or is still open past its `expires_at`), `409 already_answered` when answered or withdrawn; of two simultaneous answers exactly one wins. Answering the last open decision of a spec with a question answer or a Go (an approval answered No-go never approves) approves that spec, also when it was approved before, when it has documents, is draft or review (or blocked over one), and the answered decision sits on a task linked to it that is not a step (no decision that blocks the spec left): a `spec_updated` event with `status.to = approved` and `by = decisions_answered` is logged and one start is queued (see Specs). An answered approval queues one `approval` notice per approval for the asking session; a question keeps the per-task `decision` notice.

### `GET /taskboard/api/v1/approvals`

List approvals (never questions) in the caller's scope: query `status` (`open` default, `answered`, `withdrawn`, `expired`, `closed`, `all`; else `422 invalid_request`), `session` (the asking session), `project`, `limit` (1..200, default 100), `cursor` (opaque, from a previous `next_cursor`). `open` lists only approvals not past `expires_at`; `closed` is every approval that is not live-open (answered, withdrawn, expired, and open past `expires_at`). `200 {"items": [decision JSON + "task_title" + "project"], "next_cursor": ...}` (`next_cursor` is null on the last page). Ordering: `open` soonest `expires_at` first, then id (one page, no paging); every other status newest `created_at` first, then id descending, paged by `cursor`. `422 invalid_request` for a malformed cursor or a `cursor` with `status=open`. An agent is always limited to the approvals its own session asked (a `session` it passes is ignored). Approvals never gate: they are not part of a spec gate's `decisions` or `open_decisions` and never block a spec approval.

### `POST /taskboard/api/v1/approvals/answer`

Answer up to 50 approvals at once as the user (web and delegate listeners only; the service listener has no such route): `{"items": [{"id", "verdict": "go" | "no_go", "note" (0..2000, optional), "answer_ref" (1..200, optional, e.g. the chat event that carried the answer)}], "source"}`; `items` is 1..50 with distinct ids, `source` is optional and matches `^[a-z][a-z0-9-]{0,39}$`, else `422 invalid_request`. Items run in id order, each in its own committed transaction (never all-or-nothing): an item that loses (already answered, expired, withdrawn) never blocks the others, and should a database error end the request with a 500, the items before it stay answered. `200 {"items": [{"id", "result", "task_key"}]}` in request order; `result` is `answered`, `already_answered`, `expired` (expired or open past `expires_at`), `withdrawn` or `not_found` (absent, or not an approval; `task_key` null). `answered_via` is `web` on the web listener and `delegate:<source>` on the delegate listener (`delegate` without `source`); `answer_ref` is stored as given.

### `GET /taskboard/api/v1/projects/summary`

Per project in the caller's scope: `[{"project", "open_tasks", "waiting_decisions", "specs": {"draft": 0, "review": 0, "approved": 0, "in_progress": 0}}]`, one grouped query ordered by project. `open_tasks` counts tasks that are not `done` or `dropped`; `waiting_decisions` counts open decisions; `specs` counts live specs by status, a blocked one under its `previous_status` (deleted and archived ones are not counted), and a project with only specs is listed too. Optional `project` narrows it to one project. A relay caller sees only its own project (all with `X-Orch-Projects: *`); web and delegate callers see every project. Served on all three listeners.

Specs (base design 3.5): a spec `S-<n>` is a named bundle of markdown documents in one project, with status `draft`, `review`, `approved` (set by the user, a superleader, or an agent when no decision that blocks the spec is open), `in_progress` or `archived`, plus the stored `blocked` (S-140): a live, non-archived spec is `blocked` while any task linked to it has an open decision (question or approval, any task status), and only then (a spec in `review` or `approved` without an open decision shows its own status); `previous_status` keeps the status under the block and unblocking restores it (events `spec_blocked` / `spec_unblocked`). A spec is also `blocked` while its gate task carries the label `blocked:owner-action` (S-306, an owner-only action is pending); an approval on that task answered Go removes the label, and removing the label by hand recomputes the block. Nobody sets `blocked` directly (`422`); a PATCH status on a blocked spec writes `previous_status` (archiving unblocks), and an approval that leaves the spec blocked queues no start: every move from blocked back to approved, whatever its cause (answer, withdraw, expiry, task unlink or move), queues one (a task status change never moves the block). `in_progress` (S-182) is set by the server alone: the first step claim (`steps/next` with `claim`) on an approved spec moves it to `in_progress` (under a block, `previous_status`), with one `spec_updated` event (`status` approved to in_progress, `by = step_claimed`, `step`) and no version bump. Nobody sets it (`422`), re-sending `approved` on an in_progress spec changes nothing, a document write keeps it, a PATCH to `draft`, `review` or `archived` leaves it, and unblocking back to `in_progress` queues an `unblock` start. When no live session works on an in_progress spec any more (its assignee, its step assignees and any `spec-s-<n>-impl-*` session are all gone or not desired active in the notifier's session list), the notifier returns it to `approved` (under a block, `previous_status`), clears its assignee, reopens the ended sessions' in_progress steps with no assignee and queues an `unblock` start, with one `spec_updated` event (`by = session_ended`). Each such session is confirmed gone one by one first; a failed or empty session list, a failed lookup, a changed assignee or a step claimed by another session meanwhile releases nothing. The summary carries `previous_status`, `open_questions` and `pending_approvals`; `GET /specs?blocked=true|false` and `?status=blocked` filter. Each document (`path` like `plan.md` or `research/topic.md`: `^[a-z0-9][a-z0-9._/-]{0,119}\.md$`, no `..`) has a linear, immutable version history. A write names the version it edited (`base_version`, `0` for a new document); when another write came first it answers `412 stale_version` with `current_version` in the error object, and nothing is written. Caps: document body 192 KiB of UTF-8, 50 documents per spec (`413 payload_too_large`); version `note` up to 500 characters, at most 20 `sources` (opaque refs, `422`). A version written on an `approved` spec returns it to `review`. Spec names are unique per project among live specs; a deleted spec frees its name, answers `404` on every route, and its tasks are detached. Every write appends one event and is announced on the stream.

### `GET /taskboard/api/v1/specs`

List live specs of the caller's scope, newest first, without documents. Query: `project`, `status` (the stored status: a blocked spec matches only `status=blocked` or `blocked=true`, never `draft`, `review`, `approved` or `in_progress`; its underlying status is in `previous_status`), `blocked`, `label` (repeatable, any match), `name`, `limit` (1..200, default 50), `cursor`. Returns `{"items": [...], "next_cursor": "..."|null}`.

### `POST /taskboard/api/v1/specs`

Create a spec: `name` (`^[a-z0-9][a-z0-9-]{0,79}$`), `title` (1..200), `labels`, `project` (default as for tasks), `client_key`, `docs` (`[{path, body, note?, sources?}]`, each at version 1). `201` with the spec; a repeated `client_key` of the same creator answers `200` with the stored spec. `409 name_taken`, `403 project_forbidden`, `422 unknown_project` / `project_archived`. A new spec's `docs` must hold `research.md` (or any `research/<topic>.md`), `plan.md` and a fenced mermaid block in `plan.md`: otherwise `422 spec_documents_missing` with `error.missing` listing `research.md`, `plan.md` and/or `plan.md#mermaid`. Checked at create only.

### `GET /taskboard/api/v1/specs/{key}`

One spec: its fields, `documents` (current `path`, `version`, `size`, `sha256`, `updated_at`, `created_by`), linked task keys (`tasks`) and the open comment count (`open_comments`).

### `PATCH /taskboard/api/v1/specs/{key}`

Change `title`, `status`, `labels`, `project` (a move takes the spec's tasks along), `assignee_session` or `assignee_self`; `version` is required (`412 stale_version`). An agent that is not a superleader setting `approved` gets `409 decisions_open` with `decisions` (`[{task, id, question}]`, the open decisions that block the spec: questions and approvals on its linked tasks of any status, plan steps included) in the error object; the user and superleaders approve always, and re-sending `approved` on an approved spec changes nothing. Agents get `403 user_only` for assigning another session or clearing another session's assignment. An approval records the approved document versions in its event.

### `DELETE /taskboard/api/v1/specs/{key}`

Soft-delete a spec (the user, or on the service listener a superleader, i.e. an agent whose `X-Orch-Projects` is `*`; any other agent gets `403 superleader_only`). `204`; the spec's tasks are detached.

### `GET /taskboard/api/v1/specs/{key}/docs`

The current version of every live document, without bodies: `{"items": [...]}`.

### `GET /taskboard/api/v1/specs/{key}/docs/{path:path}`

One document version with its body (`version` query: an older one): `{path, version, body, sha256, size, note, sources, created_by, created_at}`. With `Accept: text/markdown` the raw body with `ETag: "<sha256>"` and `X-Spec-Version`; a matching `If-None-Match` answers `304`. `404` for a missing document or a removal.

### `PUT /taskboard/api/v1/specs/{key}/docs/{path:path}`

Write the next version: `body` (string, or `null` to remove the document), `base_version`, `note`, `sources`, `client_key`. `201` with the version (no body); a repeated `client_key` answers `200` with the stored version.

### `GET /taskboard/api/v1/specs/{key}/docs/{path:path}/section`

One section of a document, under the agents' tool output budget: `heading` (required) is the anchor slug the web gives the heading (lowercase, runs of characters outside `[a-z0-9]` become `-`, trimmed; the second heading with the same slug is `<slug>-2`), optional `version`. The section is the heading line and the text up to the next heading of the same or a higher level (headings inside fenced code blocks do not count). Returns `{path, version, heading, body, truncated}`; a body of 40000 characters or more is cut at a line boundary below that and `truncated` is true. `404` for a missing document or heading.

### `GET /taskboard/api/v1/specs/{key}/docs/{path:path}/versions`

One document's history, newest first, without bodies (`removed` marks a removal). Query: `limit`, `cursor`. Returns `{"items": [...], "next_cursor": <version>|null}`.

### `GET /taskboard/api/v1/specs/{key}/comments`

Comments of a spec, oldest first: `{"items": [...]}`. Query: `path` (one document), `open` (`true`: unresolved only, `false`: resolved only).

### `POST /taskboard/api/v1/specs/{key}/comments`

Comment on a spec: `body` (up to 16 KiB), optional `path`, `version` and `anchor` (a heading slug or `L<a>-L<b>`), `suggestion` (a proposed replacement of the whole document, up to 192 KiB; needs `path`; sets `suggestion_status` to `open`), `attachments` (opaque refs, at most 10), `client_key`. `201`; a repeated `client_key` of the same creator answers `200` with the stored comment. `413 payload_too_large` over a cap.

### `POST /taskboard/api/v1/specs/{key}/comments/{comment_id}/resolve`

Resolve a comment. `409 already_resolved` when it already is.

### `POST /taskboard/api/v1/specs/{key}/comments/{comment_id}/accept`

Accept a suggestion as the user (web and delegate listeners; the relay has no such route): `version` is the document's current version as the client last saw it. Writes the whole `suggestion` as the next version of the comment's document (note `Accepted proposed edit from comment <id>`, `sources` copied from the attachments), marks the suggestion `accepted` with `accepted_version` and resolves the comment, in one transaction and one event. `201` with `{"version", "comment"}`. `412 stale_version` with `current_version` when the document moved on (nothing changes), `409 already_decided`, `422 no_suggestion`.

### `POST /taskboard/api/v1/specs/{key}/comments/{comment_id}/dismiss`

Dismiss a suggestion (the user, or a superleader on the service listener; any other agent gets `403 superleader_only`; accept stays user-only): marks it `dismissed` and resolves the comment. `409 already_decided`, `422 no_suggestion`.

Plans (base design 3.17): a spec has one plan header and an ordered set of steps. A step is a task of the spec with a number (`step`, dense from 1); its body (markdown, up to 32 KiB) and todo items (up to 100) are the task ones, and title, body, status, model and refs change through `PATCH /tasks/{key}`. A step is ready when it is open and every dependency is done or dropped. Every change of the step set or order bumps the spec's `steps_version`; a write naming an older one answers `412 stale_version` with `current_steps_version`.

### `GET /taskboard/api/v1/specs/{key}/plan`

The plan header: `{goal, architecture, tech_stack, constraints, review_focus, version, updated_at, updated_by}`; `version` 0 and empty fields before the first write.

### `PUT /taskboard/api/v1/specs/{key}/plan`

Replace the plan header: `version` (the one read, 0 for the first write), `goal` (up to 500), `architecture` (up to 4000), `tech_stack` (up to 1000), `constraints` and `review_focus` (at most 50 strings of up to 1000). `200` with the header. `412 stale_version` with `current_version`, `422 invalid_request` over a cap.

### `GET /taskboard/api/v1/specs/{key}/steps`

The steps in order, without bodies: `{"items": [{key, step, title, status, assignee_session, model, refs, version, ready, todo_total, todo_done, deps}], "steps_version": n}` (`deps` are task keys).

### `PUT /taskboard/api/v1/specs/{key}/steps`

Replace the step set (the bulk path for agents): `steps_version` and `steps` (`[{n, title, body, depends_on: [n], model?, labels?, todo?: [text]}]`, `n` dense from 1; an absent optional field keeps the current value, a null `model` clears it). Keyed by `n`: new numbers are created, existing ones updated, removed steps that never started are closed `dropped` and lose their number; a set that changes nothing changes nothing. `200` with `{"keys": [...]}` in order. `409 step_in_progress` when the set removes a started or done step, `413 payload_too_large` for a body over 32 KiB, `422 dependency_cycle` / `invalid_request`.

### `POST /taskboard/api/v1/specs/{key}/steps`

Insert one step: `steps_version`, `after` (a step number, `0` for first, absent for last), `title`, `body`, `depends_on` (step numbers), `model`. Later steps are renumbered. `201` with the step as listed.

### `PUT /taskboard/api/v1/specs/{key}/steps/order`

Reorder: `steps_version` and `order` (task keys, every live step exactly once, else `422 invalid_request`). `200` with `{"steps_version": n}`.

### `POST /taskboard/api/v1/specs/{key}/steps/next`

The first ready step in order: `claim` (default false) also makes the caller its assignee and sets it `in_progress` in one guarded update, so two implementers never get the same step. A claim locks the spec first (`FOR NO KEY UPDATE`, so claims on one spec run one at a time) and moves an approved spec to `in_progress` (see Specs). `200` with the step as listed, `204` when none is ready.

### `GET /taskboard/api/v1/specs/{key}/gate`

The spec's human gate: `{key, status, approved_versions, gate_task, decisions, gate, approved, approvable, open_decisions}`. The gate task is the improvement's own task linked to the spec: its lowest-id task that is not a step and not dropped (`null` when there is none). `decisions` are that task's decisions other than withdrawn ones (`[{id, question, status, answer}]`); `gate` is `none` with no such decision, `waiting` while one is open and `open` when all are answered. `approved` is true for `approved` and `in_progress` and does not gate execution; `approved_versions` maps each document to the version the user approved (null unless approved or in_progress). `approvable` is true when no decision that blocks the spec is open (questions and approvals on its linked tasks of any status, the same set as `blocked`); `open_decisions` lists those (`[{task, id, question}]`, task id then decision id), so an agent can approve exactly when `approvable` is true. The workbench rule gates implementation on an approved spec. Only question decisions count in `decisions` and `gate`. Answering the last open decision of a draft or review spec with documents (a question, or an approval answered Go, on a non-step linked task) approves it as the user, also when it was approved before: `spec_updated` with `by = decisions_answered`, and a start is queued. Answers on step tasks never auto-approve.

### `GET /taskboard/api/v1/specs/queue`

The spec start queue per project (`?project=<slug>` narrows it; an agent sees only its projects, a superleader and the user all): `{projects: [{project, max_active_sessions, max_usage_pct, enabled, state, items}]}`, one entry per project that has queued starts or a settings row. `items` are `{id, spec, title, position, ordinal, hold_reason, created_at}` in queue order; `position` is the displayed rank 1..n. `state` is `off` (autostart is not `enabled` or a limit is unset), `idle` (configured, nothing queued), else the head's hold (`at_limit`, `usage_high`, `usage_unknown`, `usage_refused`, `orchestrator_unavailable`) or `ready`. Declared before `/specs/{key}` so the key route does not capture it.

### `POST /taskboard/api/v1/specs/queue/{start_id}/move`

Body `{"position": n}` (1-based rank, clamped) or `{"before": <start id>}`, exactly one (`422 invalid_request` otherwise or when `before` is not a queued start of the same project). Answers the project's queue. The user or a superleader; any other agent gets `403 superleader_only`. `404 not_found` outside the actor's projects, `409 not_queued` when the start already started or was removed. Logs the spec event `implementation_queue_moved`.

### `DELETE /taskboard/api/v1/specs/queue/{start_id}`

Take a queued start out of the queue for good (web and delegate listeners, the user; the service listener has no such route). `204`, `409 not_queued`; logs `implementation_trigger_removed`.

### `GET /taskboard/api/v1/projects/{slug}/autostart`

The project's autostart limits (web and delegate listeners): `{project, max_active_sessions, max_usage_pct, enabled, configured, updated_at}`; an unconfigured project returns nulls, `enabled: false`, `configured: false` and `updated_at: null`. No defaults: autostart runs only while `enabled` is true and both limits are set; `enabled` false keeps the stored limits.

### `PUT /taskboard/api/v1/projects/{slug}/autostart`

Body `{"max_active_sessions": 1..1000 | null, "max_usage_pct": 1..100 | null, "enabled": bool}`, both limit keys required, null unsets; `enabled` is optional and omitted keeps the stored value (a new row starts disabled). `422 invalid_request` for a bad value, `422 unknown_project` / `project_archived`, `503 upstream_unavailable` (checked with the orchestrator except for `default`). Answers the view above and wakes the notifier.

### `PATCH /taskboard/api/v1/specs/queue/limits`

Body `{"project": "<slug>", "enabled"?: bool, "max_active_sessions"?: 1..1000 | null, "max_usage_pct"?: 1..100 | null}` (strict, at least one of the three, else `422 invalid_request`; omitted keeps the stored value, null unsets a limit, `enabled` is not nullable). Every listener; the user or a superleader, any other agent gets `403 superleader_only`. A direct write, no approval: `updated_by` is `agent:<session>` or `user:<via>`. The project is checked as in the PUT (`422 unknown_project` / `project_archived`, `503 upstream_unavailable`, except `default`). Answers the project's queue entry (see `GET /specs/queue`) and wakes the notifier.

### `GET /taskboard/api/v1/stream`

Server-sent events (web and delegate listeners): `task_changed` with data `{"key": "T-5", "project": "default"}` whenever a task changes, and `spec_changed` with data `{"key": "S-2", "project": "default"}` plus, when the change has them, `path` and `version` (a document version), `comment_id` (a comment or a decided suggestion) and `deleted: true` (the spec was deleted). Every event carries `id: <n>`, the id of the event row that caused it. The optional `project` query parameter delivers only that project's changes. Catch-up: reconnect with the `Last-Event-ID` header or the `after_id` query parameter (the larger wins when both are given; a header that is not a number is ignored) and the stream first sends, in id order, one event per task or spec changed after that id, then the live feed. When the id is below the oldest kept event row it sends one `reset` event (data `{}`, `id` the newest row) instead: refetch the lists. A NOTIFY only wakes the stream; it also polls every 5 seconds, and a client refetches what changed.

### Errors

Every error has the shape `{"error": {"code": "<code>", "message": "<text>"}}`. Codes: `actor_required` (400), `unauthorized` (401), `forbidden` (403), `agent_required` (403), `project_forbidden` (403), `user_only` (403), `superleader_only` (403), `not_found` (404), `method_not_allowed` (405), `already_answered`, `expired`, `client_key_conflict`, `not_open`, `name_taken`, `already_resolved`, `already_decided`, `step_in_progress`, `decisions_open` and `not_queued` (409), `stale_version` (412, on a document or the plan header with `current_version`, on the steps with `current_steps_version`), `payload_too_large` (413), `invalid_request`, `no_suggestion`, `dependency_cycle`, `project_mismatch`, `unknown_project` and `project_archived` (422), `not_ready` and `upstream_unavailable` (503).

## Spec autostart

Approving a spec records one start per approval (`starts` on the spec detail, newest first, at most 10: `{id, ordinal, status, mode, project, position, hold_reason, slug, session_id, error, created_at, updated_at}`). When a blocked approved spec unblocks back to approved (last answer, withdraw, expiry, task unlink or move, label removal), a start is queued (same dedup): `trigger` `unblock` when a start of the spec was already handled, else `approval` (the spec was approved while blocked and never taken into implementation); an unblock back to `in_progress` always queues `unblock`. A start runs only while its spec (under any block) is `approved`, or `in_progress` for an `unblock` start; otherwise the notifier removes it (`error` and `implementation_trigger_removed` reason `spec_in_progress` for an `approval` start of an in_progress spec, which already has an implementer, else `spec_not_approved`). Before starting, every candidate session is checked (the spec's assignee, creator, gate task assignee, the asking session, the session of the last started start, and any session with slug `spec-s-<n>-impl-*`): the first live one is nudged (`All decisions on S-<n> answered - continue implementation` for an unblock start) and nothing starts; otherwise the start is queued per project and the notifier starts an implementation session when the project's limits allow. States of a project queue: `off`, `idle`, `ready`, `at_limit`, `usage_high`, `usage_unknown`, `usage_refused`, `orchestrator_unavailable`. Rights: every actor reads the queue within its projects; the user and a superleader reorder it; only the user removes a start; the user (web, delegate) and a superleader (`PATCH /specs/queue/limits`) set the limits and the `enabled` switch.

## Notices

A notice wakes a session through the orchestrator messages api. It is created when a decision a session asked is answered, when a label added to a task matches a label of an active session (once per task and session, never for the creator), and when the user comments on a spec, approves it, writes a document version (also by accepting a suggestion) or dismisses a suggestion: that notice goes to the spec's assignee session, else its creating session (none for a spec the user created and nobody is assigned to), and an agent's own change notifies nobody. One pending notice per spec and session absorbs the next ones. The lookup asks the orchestrator for sessions of the task's project plus superleaders (`project=<task project>&superleaders=include`), so a label notice never reaches another project's non-superleader session. The text carries only the key, the open question count and the link, `Task T-n was updated (N open questions): TASKBOARD_PUBLIC_BASE_URL/tasks/T-n` or `Spec S-n was updated (1 open question): TASKBOARD_PUBLIC_BASE_URL/specs/S-n` (`no open questions` at zero), never task or spec content. Delivery is at least once: a crash between the send and the commit re-sends. A `404` from the orchestrator (session gone) ends the notice; any other failure retries with a per-notice backoff.

## Deployment

Deploy order: the taskboard must deploy after the orchestrator release that sends `X-Orch-Projects` (agents-orchestrator PR #94); the relay listener answers `400 actor_required` without that header.

The image is `harbor.szymonrichert.pl/containers/agents-taskboard` and the chart `chart/agents-taskboard` (three Deployments: `web`, `service`, `notifier`, plus an optional fourth `delegate` that renders only when `delegateTokens` or `delegateExistingSecret` is set, with its own `<release>-delegate` Service on port 8003 and never an ingress path; every Deployment has a `migrate` init container). CI builds, tests and publishes both; the `release` job on main tags the image and the repository `vX.Y.Z` from the conventional commits since the last tag (the `next-version` command of agents-common). The ingress routes only `/taskboard` to the web service; the relay api stays in the cluster.
