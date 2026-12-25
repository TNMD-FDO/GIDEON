-- Each frontend file id names one matter document for the life of the row.
-- Lock order: tenant registry row, document row, binding row, room row, file row last.
-- The function's first read of a file row takes no lock. A reopened document's
-- release trigger takes the room row inside upload_open; the file row is taken
-- after it, and the function asks for no lock afterwards.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS owui_files (
    file_id text PRIMARY KEY CHECK (file_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'),
    doc_id text NOT NULL REFERENCES public.documents(doc_id) ON DELETE CASCADE,
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS owui_files_doc_id_idx ON public.owui_files (doc_id);
GRANT SELECT ON TABLE public.owui_files TO gideon_worker;

CREATE OR REPLACE FUNCTION public.upload_open_file(
    p_sha256 text, p_deadline_seconds integer, p_file_id text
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

    v_doc_id := encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex');
    IF EXISTS (
        SELECT 1 FROM public.owui_files AS f
        WHERE f.file_id = p_file_id AND f.doc_id <> v_doc_id
    ) THEN
        RAISE EXCEPTION 'upload file id already names another document';
    END IF;

    SELECT * INTO STRICT v_open FROM public.upload_open(p_sha256, p_deadline_seconds);

    -- A room refusal for new bytes leaves no document to reference.
    INSERT INTO public.owui_files (file_id, doc_id)
    SELECT p_file_id, d.doc_id FROM public.documents AS d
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

ALTER FUNCTION public.upload_open_file(text, integer, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_open_file(text, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_open_file(text, integer, text) TO gideon_upload;
