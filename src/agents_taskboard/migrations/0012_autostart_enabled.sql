-- Autostart enabled flag (S-183): the limits keep their values while autostart is switched off.
-- The backfill runs only when this statement adds the column, so a re-run cannot re-enable a
-- project the user turned off: projects with both limits set keep running, every other row is off.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = 'project_settings'
      AND column_name = 'enabled'
  ) THEN
    ALTER TABLE project_settings ADD COLUMN enabled boolean NOT NULL DEFAULT false;
    UPDATE project_settings SET enabled = true
    WHERE max_active_sessions IS NOT NULL AND max_usage_pct IS NOT NULL;
  END IF;
END
$$;
