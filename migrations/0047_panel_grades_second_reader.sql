-- The parent supplies the column and checks to its partitions. Existing rows retain nulls.
ALTER TABLE panel_grades
    DROP CONSTRAINT IF EXISTS panel_grades_kind_check;

ALTER TABLE panel_grades
    ADD CONSTRAINT panel_grades_kind_check CHECK (kind IN ('sitting', 'rehearsal', 'second-reader'));

ALTER TABLE panel_grades
    ADD COLUMN IF NOT EXISTS first_packet_digest text;

ALTER TABLE panel_grades
    DROP CONSTRAINT IF EXISTS panel_grades_first_packet_digest_check;

ALTER TABLE panel_grades
    ADD CONSTRAINT panel_grades_first_packet_digest_check
        CHECK ((kind = 'second-reader') = (first_packet_digest IS NOT NULL));
