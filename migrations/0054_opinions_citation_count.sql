-- Each opinion carries CourtListener's count of opinions citing its cluster
-- across the corpus, as given by the pinned snapshot.
-- Null means unread or blank upstream. gideon/worker/caselaw.py writes the count.
-- Existing table grants cover the new column for gideon_worker and gideon_ro_metrics
-- (0010), gideon_ro_turn (0033), and gideon_ro_session (0035).
-- This migration is forward-only. IF NOT EXISTS lets it run again after renumbering.

ALTER TABLE opinions ADD COLUMN IF NOT EXISTS citation_count integer;
