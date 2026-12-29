-- A Word paragraph is located by its story and numbering rule.
-- Replace both named checks in full when the runner sees a renumbered copy.

ALTER TABLE anchors
    DROP CONSTRAINT IF EXISTS anchors_kind_check,
    DROP CONSTRAINT IF EXISTS anchors_paragraph_attrs_check,
    ADD CONSTRAINT anchors_kind_check CHECK (kind IN (
        'reporter_page', 'pdf_page', 'bates', 'tr_page', 'tr_line',
        'uslm_id', 'guideline_id', 'sheet_row', 'paragraph'
    )),
    ADD CONSTRAINT anchors_paragraph_attrs_check CHECK (
        kind <> 'paragraph' OR COALESCE(
            jsonb_typeof(attrs -> 'scheme') = 'string' AND
            jsonb_typeof(attrs -> 'rule') = 'number', false
        )
    );
