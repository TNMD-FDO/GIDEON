-- Existing rows retain nulls. The parent supplies the columns and checks to its partitions.
ALTER TABLE panel_grades
    ADD COLUMN IF NOT EXISTS arm text CHECK (arm IN ('shown', 'blind')),
    ADD COLUMN IF NOT EXISTS reference_check text CHECK (reference_check IN ('holds', 'wrong-or-incomplete')),
    ADD COLUMN IF NOT EXISTS reason_code text CHECK (reason_code IN ('reference', 'answer', 'evidence', 'rubric', 'reader'));
