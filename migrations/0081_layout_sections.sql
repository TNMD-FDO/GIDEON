-- Preserve case-law and sheet sections when adding PDF layout. Replace the
-- named checks in full so a second run under a new number converges.

ALTER TABLE sections
    DROP CONSTRAINT IF EXISTS sections_section_type_check,
    ADD CONSTRAINT sections_section_type_check CHECK (section_type IN (
        'syllabus', 'headmatter', 'majority', 'plurality', 'per_curiam',
        'concurrence', 'dissent', 'concurrence_dissent', 'footnote',
        'appendix', 'order', 'unknown', 'heading', 'table', 'body', 'caption'
    ));

ALTER TABLE chunks
    DROP CONSTRAINT IF EXISTS chunks_section_type_check,
    ADD CONSTRAINT chunks_section_type_check CHECK (section_type IN (
        'syllabus', 'headmatter', 'majority', 'plurality', 'per_curiam',
        'concurrence', 'dissent', 'concurrence_dissent', 'footnote',
        'appendix', 'order', 'unknown', 'heading', 'table', 'body', 'caption'
    ));

ALTER TABLE sections
    DROP CONSTRAINT IF EXISTS sections_typed_by_check,
    ADD CONSTRAINT sections_typed_by_check CHECK (typed_by IN (
        'row', 'flag', 'element', 'line', 'markup', 'none', 'layout'
    ));
