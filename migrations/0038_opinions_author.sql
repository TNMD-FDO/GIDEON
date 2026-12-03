-- The opinion row's author comes from the dump's author_str.
-- Null means the value has yet to be carried. The empty string means the source was blank.
-- Existing table grants cover the new column for gideon_worker and gideon_ro_metrics
-- (0010), gideon_ro_turn (0033), and gideon_ro_session (0035).
-- This migration is forward-only. Corrections are appended later.

ALTER TABLE opinions
    ADD COLUMN author text
        CHECK (author IS NULL OR author = btrim(regexp_replace(author, '[[:space:]]+', ' ', 'g')));
