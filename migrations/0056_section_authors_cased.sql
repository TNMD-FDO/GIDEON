-- Each row records the author reading of a separate opinion section typed by row or line.
-- An absent row means unread. An empty author means read with no name kept.
-- written keeps a cased name as supplied. recorded keeps the court's unique cased spelling of the whole name.
-- surname keeps the court's unique cased spelling of the last word when the whole name has no match.
-- no_author_line means no author line supplied a name. two_judges means a joint author line.
-- no_recorded_author means the opinion row supplied no name. unmatched means no recorded spelling was found.
-- ambiguous means the recorded matches yielded no unique cased spelling.
-- Rows are insert-only for every role. By the developer's ruling, this forward-only migration removes
-- ambiguous rows and rows with uncased names once.

DELETE FROM section_authors
WHERE (
    basis = 'ambiguous'
    OR (
        author <> ''
        AND (
            author ~ '[[:upper:]][[:upper:]]'
            OR author !~ '^[[:upper:]]'
            OR author !~ '[[:lower:]]'
        )
    )
)
AND NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'section_authors'::regclass
      AND contype = 'c'
      AND strpos(pg_get_constraintdef(oid), '''no_recorded_author''') > 0
);

ALTER TABLE section_authors DROP CONSTRAINT section_authors_basis_check;
ALTER TABLE section_authors ADD CONSTRAINT section_authors_basis_check
    CHECK (basis IN (
        'written', 'recorded', 'surname', 'no_author_line', 'two_judges', 'no_recorded_author', 'unmatched', 'ambiguous'
    ));
