-- Refuse rows outside the sibling reader's written profile list on case-law tables.
-- The runner may see this migration again under a renumbered stem.

SET LOCAL lock_timeout = '5s'; -- exempt: a refusal's bound on a schema lock, not a tuned figure.

CREATE OR REPLACE FUNCTION public.case_law_only_row()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.documents
        WHERE doc_id = NEW.doc_id AND profile IN ('caselaw', 'authority')
    ) THEN
        RAISE EXCEPTION '% requires a caselaw or authority document', TG_TABLE_NAME
            USING ERRCODE = 'PGC01';
    END IF;
    RETURN NEW;
END;
$function$;

ALTER FUNCTION public.case_law_only_row() OWNER TO gideon;
REVOKE ALL ON FUNCTION public.case_law_only_row() FROM PUBLIC;

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.opinions
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.section_authors
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.section_forms
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.citations
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.citation_signals
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

DO $check$
DECLARE
    affected_tables text;
BEGIN
    WITH outside_list AS (
        SELECT d.doc_id FROM public.documents AS d
        WHERE (d.profile IN ('caselaw', 'authority')) IS NOT TRUE
    ), counts AS (
        SELECT 'opinions', count(*) FROM outside_list AS d
        WHERE EXISTS (SELECT 1 FROM public.opinions AS t WHERE t.doc_id = d.doc_id)
        UNION ALL
        SELECT 'section_authors', count(*) FROM outside_list AS d
        WHERE EXISTS (SELECT 1 FROM public.section_authors AS t WHERE t.doc_id = d.doc_id)
        UNION ALL
        SELECT 'section_forms', count(*) FROM outside_list AS d
        WHERE EXISTS (SELECT 1 FROM public.section_forms AS t WHERE t.doc_id = d.doc_id)
        UNION ALL
        SELECT 'citations', count(*) FROM outside_list AS d
        WHERE EXISTS (SELECT 1 FROM public.citations AS t WHERE t.doc_id = d.doc_id)
        UNION ALL
        SELECT 'citation_signals', count(*) FROM outside_list AS d
        WHERE EXISTS (SELECT 1 FROM public.citation_signals AS t WHERE t.doc_id = d.doc_id)
    )
    SELECT string_agg(table_name || ' ' || documents, ', ' ORDER BY table_name)
    INTO affected_tables
    FROM counts AS c(table_name, documents)
    WHERE documents > 0;

    IF affected_tables IS NOT NULL THEN
        RAISE EXCEPTION 'Documents outside the caselaw and authority profiles by table: %. No row was changed. The developer must trace these rows before applying the release.', affected_tables
            USING ERRCODE = 'PGC02';
    END IF;
END;
$check$;
