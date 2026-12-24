-- The metrics reader counts kept turns waiting for review and their review verdicts.
-- The question, answer, and review_block stay ungranted. A column added later stays
-- ungranted until a migration explicitly names it.

GRANT SELECT (reviewed_at, review, content_changed_at, reviewed_content_at)
ON TABLE kept_turns TO gideon_ro_metrics;
