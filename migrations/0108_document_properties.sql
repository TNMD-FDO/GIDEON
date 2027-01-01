-- A matter upload's created day and author, as the file's own metadata records them.
-- The author is matter content, so no role reads the table: the worker writes it and
-- the turn reads it through the two functions below. Lock order is unchanged:
-- upload_finish_ready already holds the document row before the properties write.
-- Reuse 0089's matter_only_row trigger function, which needs only NEW.doc_id and
-- TG_TABLE_NAME on either table. The control range is Unicode's Cc, as 0085 writes it.

CREATE TABLE IF NOT EXISTS document_properties (
    doc_id text PRIMARY KEY REFERENCES public.documents(doc_id) ON DELETE CASCADE,
    created date,
    author text
);

ALTER TABLE document_properties
    DROP CONSTRAINT IF EXISTS document_properties_present,
    ADD CONSTRAINT document_properties_present CHECK (created IS NOT NULL OR author IS NOT NULL),
    DROP CONSTRAINT IF EXISTS document_properties_created_check,
    ADD CONSTRAINT document_properties_created_check CHECK (created > DATE '1980-01-01'),
    DROP CONSTRAINT IF EXISTS document_properties_author_check,
    ADD CONSTRAINT document_properties_author_check CHECK (
        char_length(author) BETWEEN 1 AND 100 AND author = btrim(author)
        AND author !~ '[\u0001-\u001f\u007f-\u009f]'
    );

CREATE OR REPLACE TRIGGER matter_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.document_properties
FOR EACH ROW EXECUTE FUNCTION public.matter_only_row();

CREATE OR REPLACE FUNCTION public.upload_file_properties(
    p_doc_id text, p_job_id bigint, p_created date, p_author text
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    PERFORM 1 FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'ready' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'upload file properties refused';
    END IF;

    INSERT INTO public.document_properties (doc_id, created, author)
    VALUES (p_doc_id, p_created, p_author)
    ON CONFLICT (doc_id) DO UPDATE
    SET created = EXCLUDED.created, author = EXCLUDED.author;
END;
$function$;

ALTER FUNCTION public.upload_file_properties(text, bigint, date, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_file_properties(text, bigint, date, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_file_properties(text, bigint, date, text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.matter_document_properties(p_kb_ids text[], p_doc_ids text[])
RETURNS TABLE (doc_id text, created text, author text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT d.doc_id, to_char(p.created, 'YYYY-MM-DD'), p.author
    FROM public.documents AS d
    JOIN public.document_properties AS p ON p.doc_id = d.doc_id
    WHERE d.profile = 'matter' AND d.doc_id = ANY(p_doc_ids)
      AND EXISTS (
          SELECT 1 FROM public.kb_documents AS b
          WHERE b.doc_id = d.doc_id AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing'
      );
$function$;

ALTER FUNCTION public.matter_document_properties(text[], text[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_document_properties(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_document_properties(text[], text[]) TO gideon_ro_turn;
