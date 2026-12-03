-- Hook-event outbox (S-215): one pending row per spec_created, spec_updated and decision_answered
-- write, inserted in the write's transaction and pushed by the notifier to the orchestrator route
-- POST /internal/v1/hook-events. Rows are only inserted by the writes and flipped
-- pending -> sent by the notifier. A separate table from notices: those rows are addressed to a
-- session, a hook event is not.
CREATE TABLE IF NOT EXISTS hook_events (
    id              bigserial PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN ('spec_created', 'spec_updated', 'decision_answered')),
    project         text NOT NULL,
    spec            text,
    task            text,
    actor_kind      text NOT NULL CHECK (actor_kind IN ('user', 'agent')),
    detail          text,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    sent_at         timestamptz,
    attempts        integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS hook_events_pending_idx ON hook_events (id) WHERE status = 'pending';
