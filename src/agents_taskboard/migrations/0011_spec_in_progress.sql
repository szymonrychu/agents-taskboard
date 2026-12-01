-- Spec status in_progress (S-182).
--
-- The taskboard sets `in_progress` at the first plan step claim of an approved spec (also under a
-- block, where it goes to previous_status); archive clears it, nobody sets it by PATCH. Both
-- status CHECKs gain it.
--
-- Backfill: an approved spec (or one blocked over approved) with a step task already claimed or
-- done is in progress. An approved spec with a handled start but no claimed step stays approved:
-- the server cannot know that work started. No spec event is written and no start is queued, as
-- the 0002, 0009 and 0010 backfills. Idempotent and forward-only like every migration here.

SET LOCAL lock_timeout = '5s';

ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_status_check;
ALTER TABLE specs ADD CONSTRAINT specs_status_check
    CHECK (status IN ('draft', 'review', 'approved', 'in_progress', 'archived', 'blocked'));
ALTER TABLE specs DROP CONSTRAINT IF EXISTS specs_previous_status_check;
ALTER TABLE specs ADD CONSTRAINT specs_previous_status_check
    CHECK (previous_status IN ('draft', 'review', 'approved', 'in_progress'));

UPDATE specs s
SET status = CASE WHEN s.status = 'approved' THEN 'in_progress' ELSE s.status END,
    previous_status = CASE WHEN s.status = 'blocked' THEN 'in_progress' ELSE NULL END
WHERE s.deleted_at IS NULL
  AND (s.status = 'approved' OR (s.status = 'blocked' AND s.previous_status = 'approved'))
  AND EXISTS (
      SELECT 1 FROM tasks t
      WHERE t.spec_id = s.id AND t.step IS NOT NULL AND t.status IN ('in_progress', 'done'));
