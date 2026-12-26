-- Each opinion carries the family name the reporter printed in capitals for
-- each side of the recorded caption, first side then second, with a null element
-- for a side with no reading.
-- Null means unread or none read. gideon/worker/caselaw.py writes the pair.
-- Existing table grants cover the new column for gideon_worker and gideon_ro_metrics
-- (0010), gideon_ro_turn (0033), gideon_ro_session (0035), and gideon_ro_sibling (0064).
-- This migration is forward-only. IF NOT EXISTS lets it run again after renumbering.

ALTER TABLE opinions ADD COLUMN IF NOT EXISTS caption_family_names text[];
