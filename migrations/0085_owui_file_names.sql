-- Keep the frontend name only at insert. Older hooks open with a null name.
-- Lock order: tenant registry row, document row, binding row, room row, file row last.
-- The function's first read of a file row takes no lock. A reopened document's
-- release trigger takes the room row inside upload_open; the file row is taken
-- after it, and the function asks for no lock afterwards.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE owui_files ADD COLUMN IF NOT EXISTS name text;
-- The control range is Unicode's Cc exactly, the hook's own test, never the locale's class.
ALTER TABLE owui_files DROP CONSTRAINT IF EXISTS owui_files_name_check;
ALTER TABLE owui_files ADD CONSTRAINT owui_files_name_check CHECK (
    char_length(name) BETWEEN 1 AND 255 AND name = btrim(name) AND name !~ '[\u0001-\u001f\u007f-\u009f]'
);

REVOKE SELECT ON TABLE public.owui_files FROM gideon_worker;
GRANT SELECT (file_id, doc_id, seen_at) ON TABLE public.owui_files TO gideon_worker;

CREATE OR REPLACE FUNCTION public.upload_open_file(
    p_sha256 text, p_deadline_seconds integer, p_file_id text, p_name text
)
RETURNS TABLE (
    doc_id text, state text, failure_reason text, canonical_text_sha256 text,
    deadline_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_doc_id text;
    v_open record;
BEGIN
    IF p_file_id IS NULL OR p_file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'invalid upload file id';
    END IF;

    IF p_name IS NOT NULL AND (
        char_length(p_name) NOT BETWEEN 1 AND 255 OR p_name <> btrim(p_name) OR p_name ~ '[\u0001-\u001f\u007f-\u009f]'
    ) THEN
        RAISE EXCEPTION 'invalid upload file name';
    END IF;

    v_doc_id := encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex');
    IF EXISTS (
        SELECT 1 FROM public.owui_files AS f
        WHERE f.file_id = p_file_id AND f.doc_id <> v_doc_id
    ) THEN
        RAISE EXCEPTION 'upload file id already names another document';
    END IF;

    SELECT * INTO STRICT v_open FROM public.upload_open(p_sha256, p_deadline_seconds);

    -- A room refusal for new bytes leaves no document to reference.
    INSERT INTO public.owui_files (file_id, doc_id, name)
    SELECT p_file_id, d.doc_id, p_name FROM public.documents AS d
    WHERE d.doc_id = v_open.doc_id AND d.profile = 'matter'
    ON CONFLICT (file_id) DO NOTHING;

    -- A concurrent insert can win while we wait for the file id.
    IF NOT FOUND AND EXISTS (
        SELECT 1 FROM public.owui_files AS f
        WHERE f.file_id = p_file_id AND f.doc_id <> v_open.doc_id
    ) THEN
        RAISE EXCEPTION 'upload file id already names another document';
    END IF;

    RETURN QUERY SELECT v_open.doc_id, v_open.state, v_open.failure_reason,
        v_open.canonical_text_sha256, v_open.deadline_at;
END;
$function$;

ALTER FUNCTION public.upload_open_file(text, integer, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_open_file(text, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_open_file(text, integer, text, text) TO gideon_upload;

CREATE OR REPLACE FUNCTION public.upload_open_file(
    p_sha256 text, p_deadline_seconds integer, p_file_id text
)
RETURNS TABLE (
    doc_id text, state text, failure_reason text, canonical_text_sha256 text,
    deadline_at timestamptz
)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT * FROM public.upload_open_file(p_sha256, p_deadline_seconds, p_file_id, NULL);
$function$;

ALTER FUNCTION public.upload_open_file(text, integer, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_open_file(text, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_open_file(text, integer, text) TO gideon_upload;

-- One row for each asked matter document a granted base still binds; a document mid-removal
-- or bound elsewhere has none, so the turn fails closed. The name is shown only when every
-- file row agrees on it and a granted base holds a learned binding.
CREATE OR REPLACE FUNCTION public.matter_document_names(p_kb_ids text[], p_doc_ids text[])
RETURNS TABLE (doc_id text, name text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT d.doc_id,
           CASE WHEN f.files > 0 AND f.named = f.files AND f.names = 1 AND EXISTS (
               SELECT 1 FROM public.kb_documents AS b
               WHERE b.doc_id = d.doc_id AND b.kb_id = ANY(p_kb_ids)
                 AND b.learned AND b.state <> 'removing'
           ) THEN f.name END
    FROM public.documents AS d
    CROSS JOIN LATERAL (
        SELECT count(*) AS files, count(o.name) AS named, count(DISTINCT o.name) AS names, min(o.name) AS name
        FROM public.owui_files AS o WHERE o.doc_id = d.doc_id
    ) AS f
    WHERE d.profile = 'matter' AND d.doc_id = ANY(p_doc_ids)
      AND EXISTS (
          SELECT 1 FROM public.kb_documents AS b
          WHERE b.doc_id = d.doc_id AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing'
      );
$function$;

ALTER FUNCTION public.matter_document_names(text[], text[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_document_names(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_document_names(text[], text[]) TO gideon_ro_turn;
