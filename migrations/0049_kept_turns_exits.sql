-- Record when the sweep removed a kept turn's rating or chat.
-- The marks stay nullable and have no defaults or constraints.
-- A constraint failure could expose the full turn in server logs.
-- IF NOT EXISTS lets a renumbered file run again after an earlier apply.

ALTER TABLE kept_turns
    ADD COLUMN IF NOT EXISTS rating_swept_at timestamptz,
    ADD COLUMN IF NOT EXISTS chat_swept_at timestamptz;

GRANT DELETE ON TABLE kept_turns TO gideon_keeper;
