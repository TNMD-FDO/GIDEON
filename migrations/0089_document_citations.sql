-- An upload's asserted citations leave with the matter document.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS document_citations (
    doc_id text NOT NULL REFERENCES public.documents(doc_id) ON DELETE CASCADE,
    pipeline text NOT NULL CHECK (pipeline ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    char_start integer NOT NULL CHECK (char_start >= 0),
    char_end integer NOT NULL CHECK (char_end > char_start),
    cite_type text NOT NULL CHECK (cite_type IN (
        'case_cite', 'law_cite', 'journal_cite', 'unknown', 'statute',
        'guideline', 'court_rule', 'regulation', 'appendix_statute',
        'habeas_rule', 'scotus_rule', 'bare_section', 'bare_rule', 'state_code'
    )),
    cite_form text NOT NULL CHECK (cite_form IN (
        'full', 'short', 'id', 'supra', 'reference'
    )),
    reporter_cite text,
    key text,
    pattern_id text NOT NULL,
    PRIMARY KEY (doc_id, pipeline, char_start),
    UNIQUE (doc_id, pipeline, ordinal),
    CHECK (reporter_cite IS NULL OR cite_type = 'case_cite'),
    CHECK (key IS NULL OR cite_type IN (
        'statute', 'guideline', 'court_rule', 'regulation', 'appendix_statute',
        'habeas_rule', 'scotus_rule'
    )),
    -- exempt: shape bounds for public coordinates.
    CHECK (char_length(reporter_cite) BETWEEN 1 AND 256 AND reporter_cite !~ '[\u0001-\u001f\u007f-\u009f\u2028\u2029]'),
    CHECK (char_length(key) BETWEEN 1 AND 256 AND key !~ '[\u0001-\u001f\u007f-\u009f\u2028\u2029]')
);

CREATE OR REPLACE FUNCTION public.matter_only_row()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.documents
        WHERE doc_id = NEW.doc_id AND profile = 'matter'
    ) THEN
        RAISE EXCEPTION '% requires a matter document', TG_TABLE_NAME
            USING ERRCODE = 'PGC03';
    END IF;
    RETURN NEW;
END;
$function$;

ALTER FUNCTION public.matter_only_row() OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_only_row() FROM PUBLIC;

CREATE OR REPLACE TRIGGER matter_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.document_citations
FOR EACH ROW EXECUTE FUNCTION public.matter_only_row();

GRANT INSERT ON TABLE public.document_citations TO gideon_worker;
