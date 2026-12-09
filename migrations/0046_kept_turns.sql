-- Kept turns store rated Legal questions and answers without the rater's id.
-- The primary key is the only constraint. CHECK and NOT NULL failures can
-- expose the full row in server logs and psql errors. The decoder validates
-- required fields and allowed values, and the writer drops rows without an id.
-- Only gideon_keeper receives table privileges. The reader roles and PUBLIC
-- receive no grant because the table contains users' questions and answers.
-- SELECT lets the writer compare the existing row when an insert conflicts.
-- IF NOT EXISTS lets a renumbered file run again after an earlier apply.

CREATE TABLE IF NOT EXISTS kept_turns (
    rating_id text PRIMARY KEY,
    chat_id text,
    message_id text,
    model_id text,
    thumb text,
    reason text,
    question text,
    answer text,
    created_at bigint,
    updated_at bigint,
    copied_at timestamptz DEFAULT now(),
    content_changed_at timestamptz DEFAULT now()
);

GRANT USAGE ON SCHEMA public TO gideon_keeper;
GRANT SELECT, INSERT, UPDATE ON TABLE kept_turns TO gideon_keeper;
