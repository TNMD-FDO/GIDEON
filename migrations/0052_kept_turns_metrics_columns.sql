-- The metrics reader counts kept ratings using their ids, thumbs, reasons, and times.
-- The metrics reader never receives the question or answer. A column added later stays
-- ungranted until a migration explicitly names it.

GRANT SELECT (rating_id, chat_id, message_id, model_id, thumb, reason, created_at)
ON TABLE kept_turns TO gideon_ro_metrics;
