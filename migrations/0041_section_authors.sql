-- Each row records the author reading of a separate opinion section typed by line.
-- An absent row means unread. An empty author means read with no name kept.
-- written keeps the line's casing. recorded keeps the court's casing of the whole name.
-- surname keeps the court's casing of the last word when the whole name has no match.
-- no_author_line means no author line supplied a name. two_judges means a joint author line.
-- unmatched means no recorded match. ambiguous means no unique proper casing among the matches.
-- Rows are insert-only. This migration is forward-only.

CREATE TABLE section_authors (
    section_id text NOT NULL,
    pipeline text NOT NULL,
    doc_id text NOT NULL REFERENCES documents(doc_id),
    author text NOT NULL CHECK (author = btrim(regexp_replace(author, '[[:space:]]+', ' ', 'g'))),
    basis text NOT NULL CHECK (basis IN (
        'written', 'recorded', 'surname', 'no_author_line', 'two_judges', 'unmatched', 'ambiguous'
    )),
    PRIMARY KEY (section_id, pipeline),
    FOREIGN KEY (section_id, pipeline) REFERENCES sections (section_id, pipeline),
    CHECK ((author <> '') = (basis IN ('written', 'recorded', 'surname')))
);

CREATE INDEX section_authors_doc_id_idx ON section_authors (doc_id);

GRANT SELECT, INSERT ON TABLE section_authors TO gideon_worker;
GRANT SELECT ON TABLE section_authors TO gideon_ro_turn;
GRANT SELECT ON TABLE section_authors TO gideon_ro_metrics;
GRANT SELECT ON TABLE section_authors TO gideon_ro_session;
