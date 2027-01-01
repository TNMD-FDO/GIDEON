-- A timed transcript anchor identifies the layout rule and the start in milliseconds.
-- Replace both named checks in full when the runner sees a renumbered copy.

ALTER TABLE anchors
    DROP CONSTRAINT IF EXISTS anchors_kind_check,
    DROP CONSTRAINT IF EXISTS anchors_tr_time_attrs_check,
    ADD CONSTRAINT anchors_kind_check CHECK (kind IN (
        'reporter_page', 'pdf_page', 'bates', 'tr_page', 'tr_line',
        'uslm_id', 'guideline_id', 'sheet_row', 'paragraph', 'slide', 'tr_time'
    )),
    ADD CONSTRAINT anchors_tr_time_attrs_check CHECK (
        kind <> 'tr_time' OR COALESCE(
            jsonb_typeof(attrs -> 'scheme') = 'string' AND
            jsonb_typeof(attrs -> 'rule') = 'number' AND
            jsonb_typeof(attrs -> 'start_ms') = 'number', false
        )
    );
