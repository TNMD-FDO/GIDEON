-- One row per change of the kept-turn notice, on or off, at the database's
-- time. The retention sweep copies a rating only when its last update is at or
-- after the newest switch on, so ratings given before the notice are never kept.
-- The table sits beside kept_turns, so a restore brings back the copies and
-- their boundary together. Rows are appended and never updated or deleted.
-- The primary key is the only constraint, as in kept_turns. Only gideon_keeper
-- receives table privileges; IF NOT EXISTS lets a renumbered file run again.

CREATE TABLE IF NOT EXISTS keeping_switches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    state text,
    switched_at timestamptz DEFAULT now()
);

GRANT USAGE ON SCHEMA public TO gideon_keeper;
GRANT SELECT, INSERT ON TABLE keeping_switches TO gideon_keeper;
