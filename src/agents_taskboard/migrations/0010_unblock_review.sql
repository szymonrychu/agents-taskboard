-- Restore specs wrongly blocked by the old review rule (S-140, T-927).
--
-- The owner changed the rule: `blocked` means only that a task linked to the spec has an open
-- decision (question or approval). 0009 backfilled every review spec to blocked, and sync_blocked
-- kept review specs blocked afterwards. This puts every live blocked spec with no open decision on
-- a linked task back to the status under the block and clears previous_status (the CHECK
-- specs_blocked_previous needs both in one statement).
--
-- No spec event is written and no start is queued, as the 0002 and 0009 backfills: a spec that was
-- approved under the block (previous_status 'approved') returns to approved without a new
-- spec_starts row, because 0009 never queued one for it either. Idempotent (a second run finds
-- nothing blocked without a decision) and forward-only like every migration here.

SET LOCAL lock_timeout = '5s';

UPDATE specs s SET status = s.previous_status, previous_status = NULL
WHERE s.status = 'blocked' AND s.deleted_at IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM decisions d JOIN tasks t ON t.id = d.task_id
      WHERE t.spec_id = s.id AND d.status = 'open');
