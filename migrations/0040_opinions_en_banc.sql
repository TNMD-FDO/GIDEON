-- Each opinion carries its cluster's en banc verdict under gideon/worker/enbanc.py.
-- Null means unread. False means read with no admitting rule. True means an enabled rule admitted it.
-- Existing table grants cover the new column for gideon_worker and gideon_ro_metrics
-- (0010), gideon_ro_turn (0033), and gideon_ro_session (0035).
-- This migration is forward-only. Corrections are appended later.

ALTER TABLE opinions ADD COLUMN en_banc boolean;
