-- A review on a kept turn records its time, verdict, the content stamp read,
-- and the adopted question's block id. These columns stay nullable and have
-- no constraints because a failure can expose the full turn in server logs.
-- The ledger keeps only block ids and adoption times, independent of turns.
-- IF NOT EXISTS lets a renumbered file run again after an earlier apply.

ALTER TABLE kept_turns
    ADD COLUMN IF NOT EXISTS reviewed_at timestamptz,
    ADD COLUMN IF NOT EXISTS review text,
    ADD COLUMN IF NOT EXISTS reviewed_content_at timestamptz,
    ADD COLUMN IF NOT EXISTS review_block text;

CREATE TABLE IF NOT EXISTS adopted_blocks (
    block_id text PRIMARY KEY,
    adopted_at timestamptz DEFAULT now()
);

GRANT SELECT, INSERT, DELETE ON TABLE adopted_blocks TO gideon_keeper;
