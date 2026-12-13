-- S-369: the mind map external-changes source is gone (that service is replaced by any-rag), so
-- the `linked` notice reason and the notifier scan index go with it. Pending and sent `linked`
-- notices are deleted so the narrower CHECK holds; `external_change` events stay as history.
DROP INDEX IF EXISTS events_unscanned_external_change_idx;
DELETE FROM notices WHERE reason = 'linked';
ALTER TABLE notices DROP CONSTRAINT IF EXISTS notices_reason_check;
ALTER TABLE notices ADD CONSTRAINT notices_reason_check
    CHECK (reason IN ('decision', 'label', 'spec', 'approval'));
