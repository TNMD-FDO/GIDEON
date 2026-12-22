-- Spreadsheet rows use cell offsets and types in their anchor attributes.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE anchors
    DROP CONSTRAINT IF EXISTS anchors_kind_check,
    DROP CONSTRAINT IF EXISTS anchors_sheet_row_attrs_check,
    ADD CONSTRAINT anchors_kind_check CHECK (kind IN (
        'reporter_page', 'pdf_page', 'bates', 'tr_page', 'tr_line',
        'uslm_id', 'guideline_id', 'sheet_row'
    )),
    ADD CONSTRAINT anchors_sheet_row_attrs_check CHECK (
        kind <> 'sheet_row' OR COALESCE(
            jsonb_typeof(attrs -> 'scheme') = 'string' AND
            jsonb_typeof(attrs -> 'cells') = 'array', false
        )
    );

ALTER TABLE sections
    DROP CONSTRAINT IF EXISTS sections_section_type_check,
    ADD CONSTRAINT sections_section_type_check CHECK (section_type IN (
        'syllabus', 'headmatter', 'majority', 'plurality', 'per_curiam',
        'concurrence', 'dissent', 'concurrence_dissent', 'footnote',
        'appendix', 'order', 'unknown', 'heading', 'table'
    ));

ALTER TABLE chunks
    DROP CONSTRAINT IF EXISTS chunks_section_type_check,
    ADD CONSTRAINT chunks_section_type_check CHECK (section_type IN (
        'syllabus', 'headmatter', 'majority', 'plurality', 'per_curiam',
        'concurrence', 'dissent', 'concurrence_dissent', 'footnote',
        'appendix', 'order', 'unknown', 'heading', 'table'
    ));
