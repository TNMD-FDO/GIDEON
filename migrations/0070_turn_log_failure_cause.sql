-- A store failure's cause is an empty credential word, exception class name, or HTTP status.
-- The column carries no credential, exception message, or reply text.
-- This migration is forward-only. IF NOT EXISTS lets a renumbered file run again.

ALTER TABLE turn_log ADD COLUMN IF NOT EXISTS failure_cause text;
