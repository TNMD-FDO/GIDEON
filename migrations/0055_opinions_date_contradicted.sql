-- The closing pass in gideon/worker/caselaw.py records each opinion's verdict from volumedates.py.
-- Null means unread. False means read with no contradiction. True means a volume contradicts the date.
-- Existing table grants cover the new column for gideon_worker and gideon_ro_metrics
-- (0010), gideon_ro_turn (0033), and gideon_ro_session (0035).
-- This migration is forward-only. Corrections are appended later.

ALTER TABLE opinions ADD COLUMN IF NOT EXISTS decided_date_contradicted boolean;
