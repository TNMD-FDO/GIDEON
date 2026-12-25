-- Each row records the form reading of a separate opinion section.
-- An absent row means unread. A null form means read with no listed form.
-- Rows are insert-only for every role. This migration is forward-only.

CREATE TABLE IF NOT EXISTS section_forms (
    section_id text NOT NULL,
    pipeline text NOT NULL,
    doc_id text NOT NULL REFERENCES documents(doc_id),
    form text CHECK (form IN (
        'dissenting',
        'concurring',
        'concurring in the judgment',
        'concurring in part and dissenting in part',
        'concurring in part and concurring in the judgment',
        'concurring in the result',
        'dissenting in part',
        'concurring in part',
        'concurring in the judgment in part and dissenting in part',
        'concurring and dissenting',
        'dissenting in part and concurring in part',
        'concurring specially',
        'concurring in part, concurring in the judgment in part, and dissenting in part',
        'concurring in part and concurring in the result'
    )),
    PRIMARY KEY (section_id, pipeline),
    FOREIGN KEY (section_id, pipeline) REFERENCES sections (section_id, pipeline)
);

CREATE INDEX IF NOT EXISTS section_forms_doc_id_idx ON section_forms (doc_id);

GRANT SELECT, INSERT ON TABLE section_forms TO gideon_worker;
GRANT SELECT ON TABLE section_forms TO gideon_ro_turn;
GRANT SELECT ON TABLE section_forms TO gideon_ro_metrics;
GRANT SELECT ON TABLE section_forms TO gideon_ro_session;
GRANT SELECT ON TABLE section_forms TO gideon_ro_sibling;
