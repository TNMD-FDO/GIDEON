-- A slide is located by its position in the file and the slide numbering rule.
-- Replace both named checks in full when the runner sees a renumbered copy.

ALTER TABLE anchors
    DROP CONSTRAINT IF EXISTS anchors_kind_check,
    DROP CONSTRAINT IF EXISTS anchors_slide_attrs_check,
    ADD CONSTRAINT anchors_kind_check CHECK (kind IN (
        'reporter_page', 'pdf_page', 'bates', 'tr_page', 'tr_line',
        'uslm_id', 'guideline_id', 'sheet_row', 'paragraph', 'slide'
    )),
    ADD CONSTRAINT anchors_slide_attrs_check CHECK (
        kind <> 'slide' OR COALESCE(
            jsonb_typeof(attrs -> 'scheme') = 'string' AND
            jsonb_typeof(attrs -> 'rule') = 'number' AND
            jsonb_typeof(attrs -> 'position') = 'number', false
        )
    );
