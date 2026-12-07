-- Per-project default preset (S-269): the preset an approved spec starts with when it records
-- none. Nullable; an id of the orchestrator's presets (text, like specs.preset_id).
ALTER TABLE project_settings ADD COLUMN IF NOT EXISTS preset_id text;
