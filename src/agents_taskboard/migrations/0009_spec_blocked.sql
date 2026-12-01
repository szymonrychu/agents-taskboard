-- Spec "blocked" (S-140 Q12, Q13) and unblock-triggered starts (Q8).
--
-- `blocked` is a stored fifth spec status: a live, non-archived spec is blocked while any task of
-- it has an open decision (question or approval, any task status) or while its own status is
-- review. `previous_status` remembers the status it left (draft, review or approved) and is set
-- exactly while the spec is blocked; unblocking restores it.
--
-- `spec_starts.trigger` tells an approval start from one queued to resume a started spec that
-- unblocked back to approved. Every statement is idempotent. Forward-only like every migration
-- here (no down paths), and the backfill writes no events, as the 0002 backfill.

SET LOCAL lock_timeout = '5s';

ALTER TABLE specs ADD COLUMN IF NOT EXISTS previous_status text;
ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_status_check;
ALTER TABLE specs ADD CONSTRAINT specs_status_check
    CHECK (status IN ('draft', 'review', 'approved', 'archived', 'blocked'));
ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_previous_status_check;
ALTER TABLE specs ADD CONSTRAINT specs_previous_status_check
    CHECK (previous_status IN ('draft', 'review', 'approved'));

UPDATE specs s SET previous_status = s.status, status = 'blocked'
WHERE s.deleted_at IS NULL AND s.status IN ('draft', 'review', 'approved')
  AND (s.status = 'review' OR EXISTS (
      SELECT 1 FROM decisions d JOIN tasks t ON t.id = d.task_id
      WHERE t.spec_id = s.id AND d.status = 'open'));

ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_blocked_previous;
ALTER TABLE specs ADD CONSTRAINT specs_blocked_previous
    CHECK ((status = 'blocked') = (previous_status IS NOT NULL));

ALTER TABLE spec_starts ADD COLUMN IF NOT EXISTS trigger text NOT NULL DEFAULT 'approval';
ALTER TABLE spec_starts DROP CONSTRAINT IF EXISTS spec_starts_trigger_check;
ALTER TABLE spec_starts ADD CONSTRAINT spec_starts_trigger_check
    CHECK (trigger IN ('approval', 'unblock'));
