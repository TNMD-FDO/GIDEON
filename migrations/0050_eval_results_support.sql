-- Span grounding extends the append-only evaluation result record with ids,
-- verdict words, failure codes, and counts. The parent supplies the column and
-- check to its partitions. Existing rows retain nulls and table grants apply.
-- This migration is forward-only; corrections are appended later.

ALTER TABLE eval_results
    ADD COLUMN support jsonb
        CHECK (support IS NULL OR jsonb_typeof(support) = 'object');
