-- Hook events (S-271): the acting agent's session rides on each event, and `task_updated` joins
-- the kinds (task status, assignee, comment and other field writes).
ALTER TABLE hook_events ADD COLUMN IF NOT EXISTS actor_session text;
ALTER TABLE hook_events DROP CONSTRAINT IF EXISTS hook_events_kind_check;
ALTER TABLE hook_events ADD CONSTRAINT hook_events_kind_check
    CHECK (kind IN ('spec_created', 'spec_updated', 'decision_answered', 'task_updated'));
